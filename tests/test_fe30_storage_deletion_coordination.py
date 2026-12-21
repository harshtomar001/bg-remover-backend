"""FE-30 deterministic barrier tests for direct storage deletion coordination."""

from __future__ import annotations

import io
import os
import threading
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone

import pytest
from PIL import Image
from sqlalchemy import create_engine, select
from sqlalchemy.orm import sessionmaker

from app.core.config import settings
from app.db.database import Base
from app.models.image import Image as ImageRecord
from app.models.processing_job import ProcessingJob
from app.models.user import User
from app.services import image_storage_service
from app.services.image_service import delete_user_image
from app.services.job_service import (
    cleanup_expired_guest_jobs,
    cleanup_failed_submission,
    complete_claimed_job,
    stage_and_create_job,
)
from app.services.storage_coordination import acquire_storage_key_locks
from app.services.storage_orphan_service import cleanup_orphaned_storage_objects
from app.services.user_service import delete_user_account, get_locked_active_user


def _make_png_bytes() -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", (16, 16), color=(80, 150, 220)).save(buf, format="PNG")
    return buf.getvalue()


def test_fe30_direct_deletion_scenarios_a_through_e_on_live_postgres(tmp_path, monkeypatch):
    pg_url = os.getenv("FE14_TEST_POSTGRES_URL")
    if not pg_url:
        pytest.skip("FE14_TEST_POSTGRES_URL not set; skipping FE-30 live PostgreSQL deletion tests")

    storage_root = tmp_path / "fe30_storage"
    storage_root.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(image_storage_service, "STORAGE_ROOT", storage_root)
    monkeypatch.setattr(settings, "STORAGE_ROOT", storage_root)
    monkeypatch.setattr(settings, "STORAGE_BACKEND", "local")
    monkeypatch.setattr(settings, "ORPHAN_STORAGE_CLEANUP_ENABLED", True)

    engine = create_engine(pg_url, future=True)
    Base.metadata.create_all(engine)
    PgSession = sessionmaker(bind=engine, expire_on_commit=False)
    storage = image_storage_service.get_storage()

    try:
        # ------------------------------------------------------------------
        # Scenario A: Writer vs. authenticated image deletion (delete_user_image)
        # ------------------------------------------------------------------
        uid_a = uuid.uuid4()
        img_a_id = uuid.uuid4()
        orig_a = f"users/{uid_a}/originals/{img_a_id}.png"
        proc_a = f"users/{uid_a}/processed/{img_a_id}.png"

        with PgSession() as db:
            db.add(User(id=uid_a, email=f"a-{uid_a}@example.com", name="A", password_hash="h", is_active=True))
            db.flush()
            storage.save_bytes(orig_a, b"orig-a", content_type="image/png")
            storage.save_bytes(proc_a, b"proc-a-v1", content_type="image/png")
            db.add(
                ImageRecord(
                    id=img_a_id,
                    user_id=uid_a,
                    original_filename="a.png",
                    original_storage_key=orig_a,
                    processed_storage_key=proc_a,
                    content_type="image/png",
                    size_bytes=6,
                    model_used="inspyrenet",
                )
            )
            db.commit()

        writer_locked = threading.Event()
        allow_writer = threading.Event()
        deleter_finished = threading.Event()

        def _writer_a():
            with PgSession() as db_w:
                acquire_storage_key_locks(db_w, [orig_a, proc_a])
                storage.save_bytes(proc_a, b"proc-a-v2", content_type="image/png")
                writer_locked.set()
                assert allow_writer.wait(timeout=10)
                db_w.commit()

        def _deleter_a():
            assert writer_locked.wait(timeout=10)
            with PgSession() as db_d:
                assert delete_user_image(db_d, uid_a, img_a_id) is True
                deleter_finished.set()

        with ThreadPoolExecutor(max_workers=2) as pool:
            fw = pool.submit(_writer_a)
            fd = pool.submit(_deleter_a)
            assert writer_locked.wait(timeout=10)
            # Deleter must block on per-object advisory lock while writer holds it
            assert deleter_finished.wait(timeout=0.3) is False
            allow_writer.set()
            fw.result(timeout=10)
            fd.result(timeout=10)

        assert storage.exists(orig_a) is False
        assert storage.exists(proc_a) is False
        with PgSession() as db:
            assert db.scalar(select(ImageRecord).where(ImageRecord.id == img_a_id)) is None

        # ------------------------------------------------------------------
        # Scenario B: Writer vs. account deletion (delete_user_account)
        # ------------------------------------------------------------------
        uid_b = uuid.uuid4()
        with PgSession() as db:
            db.add(User(id=uid_b, email=f"b-{uid_b}@example.com", name="B", password_hash="h", is_active=True))
            db.commit()

        b_writer_locked = threading.Event()
        b_allow_writer = threading.Event()
        b_deleter_done = threading.Event()

        def _writer_b():
            with PgSession() as db_wb:
                get_locked_active_user(db_wb, uid_b)
                k_orig = f"users/{uid_b}/originals/{uuid.uuid4()}.png"
                k_proc = f"users/{uid_b}/processed/{uuid.uuid4()}.png"
                acquire_storage_key_locks(db_wb, [k_orig, k_proc])
                storage.save_bytes(k_orig, b"b-orig", content_type="image/png")
                storage.save_bytes(k_proc, b"b-proc", content_type="image/png")
                b_writer_locked.set()
                assert b_allow_writer.wait(timeout=10)
                db_wb.add(
                    ImageRecord(
                        user_id=uid_b,
                        original_filename="b.png",
                        original_storage_key=k_orig,
                        processed_storage_key=k_proc,
                        content_type="image/png",
                        size_bytes=6,
                        model_used="inspyrenet",
                    )
                )
                db_wb.commit()

        def _deleter_b():
            assert b_writer_locked.wait(timeout=10)
            with PgSession() as db_db:
                u = db_db.scalar(select(User).where(User.id == uid_b))
                assert u is not None
                delete_user_account(db_db, u)
                b_deleter_done.set()

        with ThreadPoolExecutor(max_workers=2) as pool:
            fw = pool.submit(_writer_b)
            fd = pool.submit(_deleter_b)
            assert b_writer_locked.wait(timeout=10)
            assert b_deleter_done.wait(timeout=0.3) is False
            b_allow_writer.set()
            fw.result(timeout=10)
            fd.result(timeout=10)

        with PgSession() as db:
            assert db.scalar(select(User).where(User.id == uid_b)) is None
            assert db.scalar(select(ImageRecord).where(ImageRecord.user_id == uid_b)) is None

        # ------------------------------------------------------------------
        # Scenario C: Guest publication vs. guest deletion
        # ------------------------------------------------------------------
        with PgSession() as db:
            g_job, _ = stage_and_create_job(
                db,
                user_id=None,
                original_filename="guest-c.png",
                image_bytes=_make_png_bytes(),
                content_type="image/png",
                model_name="inspyrenet",
            )
            g_job_id = g_job.id
            g_in_key = g_job.input_storage_key
            g_out_key = f"guests/{g_job_id}/processed.png"
            g_job.status = "queued"
            g_job.expires_at = datetime.now(timezone.utc) - timedelta(minutes=5)
            db.commit()

        c_pub_locked = threading.Event()
        c_allow_pub = threading.Event()
        c_clean_done = threading.Event()

        def _guest_pub():
            with PgSession() as db_gp:
                acquire_storage_key_locks(db_gp, [g_out_key])
                storage.save_bytes(g_out_key, b"guest-out", content_type="image/png")
                c_pub_locked.set()
                assert c_allow_pub.wait(timeout=10)
                db_gp.commit()

        def _guest_cleanup():
            assert c_pub_locked.wait(timeout=10)
            with PgSession() as db_gc:
                # Explicitly lock both input and output key via cleanup_expired_guest_jobs
                row = db_gc.scalar(select(ProcessingJob).where(ProcessingJob.id == g_job_id))
                assert row is not None
                row.processed_storage_key = g_out_key
                db_gc.flush()
                cleanup_expired_guest_jobs(db_gc)
                c_clean_done.set()

        with ThreadPoolExecutor(max_workers=2) as pool:
            fp = pool.submit(_guest_pub)
            fc = pool.submit(_guest_cleanup)
            assert c_pub_locked.wait(timeout=10)
            assert c_clean_done.wait(timeout=0.3) is False
            c_allow_pub.set()
            fp.result(timeout=10)
            fc.result(timeout=10)

        assert storage.exists(g_in_key) is False
        assert storage.exists(g_out_key) is False

        # ------------------------------------------------------------------
        # Scenario D: Failed writer compensation vs. orphan cleanup
        # ------------------------------------------------------------------
        with PgSession() as db:
            f_job, _ = stage_and_create_job(
                db,
                user_id=None,
                original_filename="fail-comp.png",
                image_bytes=_make_png_bytes(),
                content_type="image/png",
                model_name="inspyrenet",
            )
            f_in_key = f_job.input_storage_key
            cleanup_failed_submission(db, f_job)
            assert storage.exists(f_in_key) is False
            res_orphan = cleanup_orphaned_storage_objects(db, grace_seconds=0, dry_run=False)
            assert res_orphan["errors"] == 0

        # ------------------------------------------------------------------
        # Scenario E: Multi-object opposite-order deadlock prevention
        # ------------------------------------------------------------------
        k1 = f"users/{uuid.uuid4()}/originals/1.png"
        k2 = f"users/{uuid.uuid4()}/processed/2.png"

        def _lock_forward():
            with PgSession() as db1:
                acquire_storage_key_locks(db1, [k1, k2])
                db1.commit()

        def _lock_reverse():
            with PgSession() as db2:
                acquire_storage_key_locks(db2, [k2, k1])
                db2.commit()

        with ThreadPoolExecutor(max_workers=4) as pool:
            futs = [pool.submit(_lock_forward if i % 2 == 0 else _lock_reverse) for i in range(10)]
            for f in futs:
                f.result(timeout=10)
    finally:
        engine.dispose()
