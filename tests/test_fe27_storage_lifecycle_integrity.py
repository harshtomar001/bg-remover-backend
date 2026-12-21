"""FE-27 storage lifecycle integrity, orphan cleanup, post-commit/pre-ack crash, and S3 tests."""

from __future__ import annotations

import hashlib
import io
import os
import subprocess
import sys
import threading
import time
import uuid
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

import pytest
import redis
from celery import Celery
from PIL import Image
from sqlalchemy import create_engine, select
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.core.config import settings
from app.db.database import Base
from app.models.image import Image as ImageRecord
from app.models.job_dispatch_outbox import JobDispatchOutbox
from app.models.processing_job import ProcessingJob
from app.models.user import User
from app.services import image_storage_service, maintenance_gate
from app.services.job_service import stage_and_create_job
from app.services.outbox_service import dispatch_outbox_event_for_job
from app.services.s3_storage import S3ObjectStorage
from app.services.storage_interface import StorageError
from app.services.storage_orphan_service import cleanup_orphaned_storage_objects

POSTCOMMIT_REDIS_URL = "redis://127.0.0.1:6379/13"
POSTCOMMIT_QUEUE = "fe27_postcommit_queue"


def _make_png_bytes() -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", (16, 16), color=(50, 140, 210)).save(buf, format="PNG")
    return buf.getvalue()


def test_orphan_cleanup_protects_live_active_and_grace_objects(tmp_path, monkeypatch):
    storage_root = tmp_path / "orphan_storage"
    storage_root.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(image_storage_service, "STORAGE_ROOT", storage_root)
    monkeypatch.setattr(settings, "STORAGE_ROOT", storage_root)
    monkeypatch.setattr(settings, "STORAGE_BACKEND", "local")

    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Base.metadata.create_all(engine)
    SessionFactory = sessionmaker(bind=engine, expire_on_commit=False)

    now = datetime.now(timezone.utc)
    old_ts = (now - timedelta(hours=3)).timestamp()

    try:
        storage = image_storage_service.get_storage()
        with SessionFactory() as db:
            uid = uuid.uuid4()
            db.add(
                User(
                    id=uid,
                    email=f"orph-{uid}@example.com",
                    name="Orphan User",
                    password_hash="hashed",
                    is_active=True,
                )
            )
            # 1. Referenced completed image
            ref_orig = f"users/{uid}/orig.png"
            ref_proc = f"users/{uid}/proc.png"
            storage.save_bytes(ref_orig, b"orig", content_type="image/png")
            storage.save_bytes(ref_proc, b"proc", content_type="image/png")
            db.add(
                ImageRecord(
                    user_id=uid,
                    original_filename="a.png",
                    original_storage_key=ref_orig,
                    processed_storage_key=ref_proc,
                    content_type="image/png",
                    size_bytes=4,
                    model_used="inspyrenet",
                )
            )

            # 2. Active processing job with uncommitted processed.png
            active_job, _ = stage_and_create_job(
                db,
                user_id=None,
                original_filename="active.png",
                image_bytes=_make_png_bytes(),
                content_type="image/png",
                model_name="inspyrenet",
            )
            active_proc = f"guests/{active_job.id}/processed.png"
            storage.save_bytes(active_proc, b"active-out", content_type="image/png")

            # 3. Failed job with orphaned processed.png older than grace
            failed_job, _ = stage_and_create_job(
                db,
                user_id=None,
                original_filename="failed.png",
                image_bytes=_make_png_bytes(),
                content_type="image/png",
                model_name="inspyrenet",
            )
            failed_job.status = "failed"
            outbox_row = db.scalar(select(JobDispatchOutbox).where(JobDispatchOutbox.job_id == failed_job.id))
            if outbox_row is not None:
                outbox_row.status = "failed"
            db.commit()
            orphan_key = f"guests/{failed_job.id}/processed.png"
            storage.save_bytes(orphan_key, b"orphan-out", content_type="image/png")

            # 4. Recent unreferenced object within grace window
            recent_orphan = f"guests/{uuid.uuid4()}/processed.png"
            storage.save_bytes(recent_orphan, b"recent", content_type="image/png")

            # Backdate mtimes for items 1, 2, 3
            for k in (ref_orig, ref_proc, active_proc, orphan_key):
                p = storage.resolve_path(k)
                os.utime(p, (old_ts, old_ts))

            dry = cleanup_orphaned_storage_objects(db, grace_seconds=3600, dry_run=True, now=now)
            assert dry["would_delete"] == 1
            assert storage.exists(orphan_key) is True

            res1 = cleanup_orphaned_storage_objects(db, grace_seconds=3600, dry_run=False, now=now)
            assert res1["deleted"] == 1
            assert res1["skipped_referenced"] >= 2
            assert res1["skipped_active"] == 1
            assert res1["skipped_grace"] == 3
            assert storage.exists(orphan_key) is False
            assert storage.exists(ref_orig) is True
            assert storage.exists(ref_proc) is True
            assert storage.exists(active_proc) is True
            assert storage.exists(recent_orphan) is True

            # Idempotent second run
            res2 = cleanup_orphaned_storage_objects(db, grace_seconds=3600, dry_run=False, now=now)
            assert res2["deleted"] == 0
    finally:
        Base.metadata.drop_all(engine)
        engine.dispose()


def _spawn_post_commit_worker(
    *,
    pg_url: str,
    storage_root: Path,
    log_file: Path,
    hold_flag: Path | None = None,
) -> subprocess.Popen:
    flag_str = str(hold_flag) if hold_flag is not None else ""
    runner = f"""
import time
from pathlib import Path
from app.core.config import settings
from app.services import image_storage_service
from app.worker import tasks as worker_tasks
from app.worker.celery_app import celery_app

settings.STORAGE_BACKEND = "local"
settings.STORAGE_ROOT = Path({str(storage_root)!r})
image_storage_service.STORAGE_ROOT = Path({str(storage_root)!r})
image_storage_service._storage_instance = None
settings.WORKER_PRELOAD_MODEL = False

celery_app.conf.broker_url = {POSTCOMMIT_REDIS_URL!r}
celery_app.conf.result_backend = {POSTCOMMIT_REDIS_URL!r}
celery_app.conf.task_default_queue = {POSTCOMMIT_QUEUE!r}

class FastModel:
    def remove_background(self, img):
        return img.convert("RGBA")

worker_tasks.get_or_load_model = lambda _name: FastModel()

flag_path = {flag_str!r}
if flag_path:
    orig_complete = worker_tasks.complete_claimed_job
    def _wrapped_complete(*args, **kwargs):
        res = orig_complete(*args, **kwargs)
        Path(flag_path).write_text("committed", encoding="utf-8")
        time.sleep(30.0)
        return res
    worker_tasks.complete_claimed_job = _wrapped_complete

celery_app.worker_main(["worker", "--pool=solo", "-Q", {POSTCOMMIT_QUEUE!r}, "--loglevel=INFO", "--without-gossip", "--without-mingle"])
"""
    parsed = urlparse(pg_url)
    env = os.environ.copy()
    env["DATABASE_URL"] = pg_url
    if parsed.hostname:
        env["DB_HOST"] = parsed.hostname
    if parsed.port:
        env["DB_PORT"] = str(parsed.port)
    if parsed.username:
        env["DB_USER"] = parsed.username
    if parsed.password:
        env["DB_PASSWORD"] = parsed.password
    if parsed.path and parsed.path.strip("/"):
        env["DB_NAME"] = parsed.path.strip("/")
    env["CELERY_BROKER_URL"] = POSTCOMMIT_REDIS_URL
    env["CELERY_RESULT_BACKEND"] = POSTCOMMIT_REDIS_URL
    env["WORKER_PRELOAD_MODEL"] = "false"
    env["WORKER_METRICS_ENABLED"] = "false"
    fh = open(log_file, "w", encoding="utf-8")
    return subprocess.Popen(
        [sys.executable, "-c", runner],
        env=env,
        stdout=fh,
        stderr=subprocess.STDOUT,
    )


def test_post_commit_pre_ack_worker_kill_and_redelivery(tmp_path, monkeypatch):
    pg_url = os.getenv("FE14_TEST_POSTGRES_URL")
    if not pg_url:
        pytest.skip("FE14_TEST_POSTGRES_URL not set; skipping post-commit/pre-ack test")

    redis_client = redis.Redis.from_url(POSTCOMMIT_REDIS_URL, decode_responses=True, socket_connect_timeout=2)
    try:
        redis_client.ping()
    except Exception:
        pytest.skip("Live Redis not available on 127.0.0.1:6379")

    redis_client.flushdb()
    storage_root = tmp_path / "postcommit_storage"
    storage_root.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(image_storage_service, "STORAGE_ROOT", storage_root)
    monkeypatch.setattr(settings, "STORAGE_ROOT", storage_root)
    monkeypatch.setattr(settings, "STORAGE_BACKEND", "local")
    monkeypatch.setattr(maintenance_gate, "_get_redis_client", lambda: redis_client)
    monkeypatch.setenv("CELERY_BROKER_URL", POSTCOMMIT_REDIS_URL)
    monkeypatch.setenv("CELERY_RESULT_BACKEND", POSTCOMMIT_REDIS_URL)

    engine = create_engine(pg_url, future=True)
    Base.metadata.create_all(engine)
    PgSession = sessionmaker(bind=engine, expire_on_commit=False)

    sender_app = Celery("fe27_sender", set_as_current=False)
    sender_app.conf.broker_url = POSTCOMMIT_REDIS_URL
    sender_app.conf.result_backend = POSTCOMMIT_REDIS_URL

    proc1 = None
    proc2 = None
    try:
        hold_flag = tmp_path / "post_commit_pre_ack.flag"
        proc1 = _spawn_post_commit_worker(
            pg_url=pg_url,
            storage_root=storage_root,
            log_file=tmp_path / "w1.log",
            hold_flag=hold_flag,
        )
        with PgSession() as db:
            job, _ = stage_and_create_job(
                db,
                user_id=None,
                original_filename="post-commit.png",
                image_bytes=_make_png_bytes(),
                content_type="image/png",
                model_name="inspyrenet",
            )
            job_id = job.id
            dispatch_outbox_event_for_job(
                db,
                job_id,
                publish_fn=lambda j, _r: sender_app.send_task(
                    "app.worker.tasks.process_background_removal",
                    args=[str(j.id)],
                    task_id=str(j.id),
                    queue=POSTCOMMIT_QUEUE,
                ),
            )

        deadline = time.monotonic() + 30.0
        while time.monotonic() < deadline and not hold_flag.exists():
            time.sleep(0.25)
        assert hold_flag.exists(), "Worker1 did not reach post-commit/pre-ack hold point"

        # DB already committed status='completed' before ACK!
        with PgSession() as db:
            row = db.scalar(select(ProcessingJob).where(ProcessingJob.id == job_id))
            assert row is not None and row.status == "completed" and row.attempts == 1
        out_path = storage_root / f"guests/{job_id}/processed.png"
        assert out_path.is_file()
        original_hash = hashlib.sha256(out_path.read_bytes()).hexdigest()

        # Kill worker1 BEFORE Celery ACKs
        proc1.kill()
        proc1.wait(timeout=5)
        proc1 = None

        # Start replacement worker2 and also explicitly redeliver task
        proc2 = _spawn_post_commit_worker(
            pg_url=pg_url,
            storage_root=storage_root,
            log_file=tmp_path / "w2.log",
        )
        sender_app.send_task(
            "app.worker.tasks.process_background_removal",
            args=[str(job_id)],
            task_id=f"{job_id}-redelivery",
            queue=POSTCOMMIT_QUEUE,
        )
        time.sleep(3.0)

        with PgSession() as db:
            row = db.scalar(select(ProcessingJob).where(ProcessingJob.id == job_id))
            outbox = db.scalar(select(JobDispatchOutbox).where(JobDispatchOutbox.job_id == job_id))
            assert row is not None and row.status == "completed" and row.attempts == 1
            assert outbox is not None and outbox.status == "delivered"
            # Orphan cleanup must NOT delete completed job output
            orphan_res = cleanup_orphaned_storage_objects(db, grace_seconds=0)
            assert orphan_res["deleted"] == 0

        assert out_path.is_file()
        assert hashlib.sha256(out_path.read_bytes()).hexdigest() == original_hash
    finally:
        for p in (proc1, proc2):
            if p is not None and p.poll() is None:
                p.kill()
                p.wait(timeout=5)
        redis_client.flushdb()
        engine.dispose()


def test_s3_object_storage_lifecycle_via_loopback_http_s3_server():
    store: dict[str, tuple[bytes, str, datetime]] = {}
    lock = threading.Lock()

    class _S3Handler(BaseHTTPRequestHandler):
        def log_message(self, *_args):
            return

        def _extract_key(self) -> str:
            parsed = urlparse(self.path)
            parts = parsed.path.lstrip("/").split("/", 1)
            return parts[1] if len(parts) == 2 else ""

        def do_HEAD(self):
            key = self._extract_key()
            if not key:
                self.send_response(200)
                self.end_headers()
                return
            with lock:
                item = store.get(key)
            if item is None:
                self.send_response(404)
                self.end_headers()
                return
            data, ctype, _mtime = item
            self.send_response(200)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()

        def do_GET(self):
            parsed = urlparse(self.path)
            qs = parse_qs(parsed.query)
            if qs.get("list-type") == ["2"]:
                prefix = qs.get("prefix", [""])[0]
                root = ET.Element("ListBucketResult", xmlns="http://s3.amazonaws.com/doc/2006-03-01/")
                ET.SubElement(root, "IsTruncated").text = "false"
                with lock:
                    items = [(k, v) for k, v in store.items() if k.startswith(prefix)]
                for k, (data, _ctype, mtime) in sorted(items):
                    c = ET.SubElement(root, "Contents")
                    ET.SubElement(c, "Key").text = k
                    ET.SubElement(c, "LastModified").text = mtime.strftime("%Y-%m-%dT%H:%M:%SZ")
                    ET.SubElement(c, "Size").text = str(len(data))
                body = ET.tostring(root, encoding="utf-8", xml_declaration=True)
                self.send_response(200)
                self.send_header("Content-Type", "application/xml")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return

            key = self._extract_key()
            with lock:
                item = store.get(key)
            if item is None:
                self.send_response(404)
                self.end_headers()
                return
            data, ctype, _mtime = item
            self.send_response(200)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def do_PUT(self):
            key = self._extract_key()
            length = int(self.headers.get("Content-Length", "0"))
            data = self.rfile.read(length)
            ctype = self.headers.get("Content-Type", "application/octet-stream")
            with lock:
                store[key] = (data, ctype, datetime.now(timezone.utc))
            self.send_response(200)
            self.end_headers()

        def do_DELETE(self):
            key = self._extract_key()
            with lock:
                store.pop(key, None)
            self.send_response(204)
            self.end_headers()

        def do_POST(self):
            length = int(self.headers.get("Content-Length", "0"))
            body = self.rfile.read(length)
            tree = ET.fromstring(body)
            with lock:
                for key_el in tree.findall(".//Key"):
                    if key_el.text:
                        store.pop(key_el.text, None)
            resp = b'<DeleteResult xmlns="http://s3.amazonaws.com/doc/2006-03-01/"></DeleteResult>'
            self.send_response(200)
            self.send_header("Content-Type", "application/xml")
            self.send_header("Content-Length", str(len(resp)))
            self.end_headers()
            self.wfile.write(resp)

    server = ThreadingHTTPServer(("127.0.0.1", 0), _S3Handler)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()

    try:
        s3 = S3ObjectStorage(
            bucket="fe27-test-bucket",
            region="us-east-1",
            endpoint_url=f"http://127.0.0.1:{port}",
            access_key_id="test-key",
            secret_access_key="test-secret",
            prefix="bgremove",
            addressing_style="path",
        )
        s3.check_readiness()
        s3.save_bytes("guests/g1/processed.png", b"png-v1", content_type="image/png")
        assert s3.exists("guests/g1/processed.png") is True
        assert s3.read_bytes("guests/g1/processed.png") == b"png-v1"

        # Overwrite & stream
        s3.save_bytes("guests/g1/processed.png", b"png-v2", content_type="image/png")
        with s3.open_stream("guests/g1/processed.png") as stream:
            assert b"".join(stream.iter_chunks()) == b"png-v2"

        listed = list(s3.list_objects("guests/g1"))
        assert len(listed) == 1 and listed[0][0] == "guests/g1/processed.png"

        # Idempotent delete & missing object
        assert s3.delete_object("guests/g1/processed.png") is True
        assert s3.delete_object("guests/g1/processed.png") is True
        assert s3.exists("guests/g1/processed.png") is False
        with pytest.raises(FileNotFoundError):
            s3.read_bytes("guests/g1/processed.png")
    finally:
        server.shutdown()
        server.server_close()
