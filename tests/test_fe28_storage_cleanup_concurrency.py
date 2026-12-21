"""FE-28 orphan cleanup concurrency, advisory lock, TOCTOU, and S3 pagination tests."""

from __future__ import annotations

import io
import os
import threading
import uuid
import xml.etree.ElementTree as ET
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

import pytest
from PIL import Image
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.core.config import settings
from app.db.database import Base
from app.models.image import Image as ImageRecord
from app.models.processing_job import ProcessingJob
from app.models.user import User
from app.services import image_storage_service
from app.services.job_service import complete_claimed_job, stage_and_create_job
from app.services.s3_storage import S3ObjectStorage
from app.services.storage_interface import StorageError
from app.services.storage_orphan_service import cleanup_orphaned_storage_objects


def _make_png_bytes() -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", (16, 16), color=(70, 150, 220)).save(buf, format="PNG")
    return buf.getvalue()


def test_orphan_cleanup_defaults_to_dry_run(tmp_path, monkeypatch):
    storage_root = tmp_path / "dry_storage"
    storage_root.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(image_storage_service, "STORAGE_ROOT", storage_root)
    monkeypatch.setattr(settings, "STORAGE_ROOT", storage_root)
    monkeypatch.setattr(settings, "STORAGE_BACKEND", "local")
    monkeypatch.setattr(settings, "ORPHAN_STORAGE_CLEANUP_ENABLED", False)

    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    Base.metadata.create_all(engine)
    SessionFactory = sessionmaker(bind=engine, expire_on_commit=False)

    try:
        storage = image_storage_service.get_storage()
        orphan_key = f"guests/{uuid.uuid4()}/processed.png"
        storage.save_bytes(orphan_key, b"orphan", content_type="image/png")

        with SessionFactory() as db:
            res = cleanup_orphaned_storage_objects(db, grace_seconds=0)
            assert res["would_delete"] == 1
            assert res["deleted"] == 0
        assert storage.exists(orphan_key) is True
    finally:
        Base.metadata.drop_all(engine)
        engine.dispose()


def test_s3_list_objects_pagination_dedup_and_error_surfacing():
    # 5 objects paged 2 at a time, with an intentional duplicate key across page 1 & 2
    pages_called = 0
    fail_list = False
    all_keys = [
        "bgremove/guests/j1/processed.png",
        "bgremove/guests/j2/processed.png",
        "bgremove/guests/j3/processed.png",
        "bgremove/guests/j4/processed.png",
        "bgremove/guests/j5/processed.png",
    ]

    class _PagedS3Handler(BaseHTTPRequestHandler):
        def log_message(self, *_args):
            return

        def do_GET(self):
            nonlocal pages_called
            if fail_list:
                self.send_response(500)
                self.end_headers()
                return
            qs = parse_qs(urlparse(self.path).query)
            prefix = qs.get("prefix", [""])[0]
            token = qs.get("continuation-token", [None])[0]
            matching = [k for k in all_keys if k.startswith(prefix)]
            pages_called += 1
            if not matching:
                chunk, next_tok, trunc = [], None, "false"
            elif token is None:
                chunk, next_tok, trunc = matching[0:2], "page2", "true"
            elif token == "page2":
                # Repeat matching[1] to test cross-page deduplication
                chunk, next_tok, trunc = [matching[1], matching[2], matching[3]], "page3", "true"
            else:
                chunk, next_tok, trunc = matching[4:5], None, "false"

            root = ET.Element("ListBucketResult", xmlns="http://s3.amazonaws.com/doc/2006-03-01/")
            ET.SubElement(root, "IsTruncated").text = trunc
            if next_tok:
                ET.SubElement(root, "NextContinuationToken").text = next_tok
            for k in chunk:
                c = ET.SubElement(root, "Contents")
                ET.SubElement(c, "Key").text = k
                ET.SubElement(c, "LastModified").text = "2026-01-01T00:00:00Z"
                ET.SubElement(c, "Size").text = "10"
            body = ET.tostring(root, encoding="utf-8", xml_declaration=True)
            self.send_response(200)
            self.send_header("Content-Type", "application/xml")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    server = ThreadingHTTPServer(("127.0.0.1", 0), _PagedS3Handler)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()

    try:
        s3 = S3ObjectStorage(
            bucket="fe28-paged",
            region="us-east-1",
            endpoint_url=f"http://127.0.0.1:{port}",
            access_key_id="k",
            secret_access_key="s",
            prefix="bgremove",
            addressing_style="path",
        )
        items = list(s3.list_objects("guests"))
        assert pages_called == 3
        assert [k for k, _ in items] == [
            "guests/j1/processed.png",
            "guests/j2/processed.png",
            "guests/j3/processed.png",
            "guests/j4/processed.png",
            "guests/j5/processed.png",
        ]
        # Empty prefix
        assert list(s3.list_objects("nonexistent")) == []
        # Listing error surfaces StorageError
        fail_list = True
        with pytest.raises(StorageError):
            list(s3.list_objects("guests"))
    finally:
        server.shutdown()
        server.server_close()


def test_live_postgres_orphan_cleanup_concurrency_and_advisory_lock(tmp_path, monkeypatch):
    pg_url = os.getenv("FE14_TEST_POSTGRES_URL")
    if not pg_url:
        pytest.skip("FE14_TEST_POSTGRES_URL not set; skipping live PG orphan concurrency test")

    storage_root = tmp_path / "pg_orphan_storage"
    storage_root.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(image_storage_service, "STORAGE_ROOT", storage_root)
    monkeypatch.setattr(settings, "STORAGE_ROOT", storage_root)
    monkeypatch.setattr(settings, "STORAGE_BACKEND", "local")
    monkeypatch.setattr(settings, "ORPHAN_STORAGE_CLEANUP_ENABLED", True)

    engine = create_engine(pg_url, future=True)
    Base.metadata.create_all(engine)
    PgSession = sessionmaker(bind=engine, expire_on_commit=False)

    try:
        storage = image_storage_service.get_storage()
        race_key = f"guests/{uuid.uuid4()}/processed.png"
        storage.save_bytes(race_key, b"race-output", content_type="image/png")

        # 1. TOCTOU race: another PG transaction commits a reference while cleanup is paused mid-scan
        in_list = threading.Event()
        proceed = threading.Event()
        orig_list = storage.list_objects

        def _barrier_list():
            items = list(orig_list())
            in_list.set()
            proceed.wait(timeout=10)
            return iter(items)

        monkeypatch.setattr(storage, "list_objects", _barrier_list)

        def _run_cleanup_a():
            with PgSession() as db_a:
                return cleanup_orphaned_storage_objects(db_a, grace_seconds=0, dry_run=False)

        with ThreadPoolExecutor(max_workers=2) as pool:
            fut_a = pool.submit(_run_cleanup_a)
            assert in_list.wait(timeout=10)

            # Concurrent cleanup B must be rejected by PostgreSQL advisory lock
            with PgSession() as db_b:
                res_b = cleanup_orphaned_storage_objects(db_b, grace_seconds=0, dry_run=False)
                assert res_b["skipped_locked"] == 1
                assert res_b["deleted"] == 0

            # Concurrent transaction commits a User + ImageRecord referencing race_key
            with PgSession() as db_c:
                uid = uuid.uuid4()
                db_c.add(
                    User(
                        id=uid,
                        email=f"toctou-{uid}@example.com",
                        name="TOCTOU User",
                        password_hash="hashed",
                        is_active=True,
                    )
                )
                db_c.flush()
                db_c.add(
                    ImageRecord(
                        user_id=uid,
                        original_filename="race.png",
                        original_storage_key=f"users/{uid}/orig.png",
                        processed_storage_key=race_key,
                        content_type="image/png",
                        size_bytes=11,
                        model_used="inspyrenet",
                    )
                )
                db_c.commit()

            proceed.set()
            res_a = fut_a.result(timeout=10)
            assert res_a["deleted"] == 0
            assert res_a["skipped_referenced"] >= 1
            assert storage.exists(race_key) is True

        # 2. Storage delete failure is accounted in errors without claiming deletion
        monkeypatch.setattr(storage, "list_objects", orig_list)
        err_key = f"guests/{uuid.uuid4()}/processed.png"
        storage.save_bytes(err_key, b"err", content_type="image/png")
        monkeypatch.setattr(storage, "delete_object", lambda _k: (_ for _ in ()).throw(StorageError("s3 err")))
        with PgSession() as db_err:
            res_err = cleanup_orphaned_storage_objects(db_err, grace_seconds=0, dry_run=False)
            assert res_err["errors"] == 1
            assert res_err["deleted"] == 0
    finally:
        engine.dispose()
