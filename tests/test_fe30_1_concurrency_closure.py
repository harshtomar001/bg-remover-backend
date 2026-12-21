"""FE-30.1 deterministic live PostgreSQL concurrency closure tests (Scenarios A & B)."""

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
    stage_and_create_job,
)
from app.services.storage_coordination import acquire_storage_key_locks
from app.services.storage_orphan_service import cleanup_orphaned_storage_objects


def _make_png_bytes() -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", (16, 16), color=(90, 160, 220)).save(buf, format="PNG")
    return buf.getvalue()


def test_fe30_1_scenario_a_concurrent_compensation_vs_orphan_cleanup(tmp_path, monkeypatch):
    pg_url = os.getenv("FE14_TEST_POSTGRES_URL")
    if not pg_url:
        pytest.skip("FE14_TEST_POSTGRES_URL not set; skipping FE-30.1 live PostgreSQL test")

    storage_root = tmp_path / "fe30_1_a"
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
        # Create a durable job first so cleanup_failed_submission has a target row,
        # while a concurrent failed writer holds the key lock and then rolls back.
        with PgSession() as db_init:
            job, _ = stage_and_create_job(
                db_init,
                user_id=None,
                original_filename="race-comp.png",
                image_bytes=_make_png_bytes(),
                content_type="image/png",
                model_name="inspyrenet",
            )
            job_id = job.id
            target_key = job.input_storage_key

        writer_locked = threading.Event()
        release_writer = threading.Event()
        comp_started = threading.Event()
        orphan_started = threading.Event()

        def _failing_writer():
            with PgSession() as db_w:
                acquire_storage_key_locks(db_w, [target_key])
                storage.save_bytes(target_key, b"re-staged-bytes", content_type="image/png")
                writer_locked.set()
                assert release_writer.wait(timeout=10)
                db_w.rollback()

        def _compensation_worker():
            assert writer_locked.wait(timeout=10)
            comp_started.set()
            with PgSession() as db_comp:
                row = db_comp.scalar(select(ProcessingJob).where(ProcessingJob.id == job_id))
                if row is not None:
                    cleanup_failed_submission(db_comp, row)

        def _orphan_worker():
            assert writer_locked.wait(timeout=10)
            orphan_started.set()
            with PgSession() as db_orp:
                return cleanup_orphaned_storage_objects(db_orp, grace_seconds=0, dry_run=False)

        with ThreadPoolExecutor(max_workers=3) as pool:
            fw = pool.submit(_failing_writer)
            fc = pool.submit(_compensation_worker)
            fo = pool.submit(_orphan_worker)

            assert writer_locked.wait(timeout=10)
            assert comp_started.wait(timeout=10)
            assert orphan_started.wait(timeout=10)
            # Small pause so both contenders actually hit the lock/contention window before rollback
            threading.Event().wait(0.2)
            release_writer.set()

            fw.result(timeout=10)
            fc.result(timeout=10)
            orphan_res = fo.result(timeout=10)

        assert orphan_res["errors"] == 0
        # Final sweep removes any remaining unreferenced object if orphan ran before compensation
        with PgSession() as db_final:
            cleanup_orphaned_storage_objects(db_final, grace_seconds=0, dry_run=False)
            assert db_final.scalar(select(ProcessingJob).where(ProcessingJob.id == job_id)) is None
        assert storage.exists(target_key) is False
    finally:
        engine.dispose()


def test_fe30_1_scenario_b_service_level_opposite_key_order_deadlock_prevention(tmp_path, monkeypatch):
    pg_url = os.getenv("FE14_TEST_POSTGRES_URL")
    if not pg_url:
        pytest.skip("FE14_TEST_POSTGRES_URL not set; skipping FE-30.1 live PostgreSQL test")

    storage_root = tmp_path / "fe30_1_b"
    storage_root.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(image_storage_service, "STORAGE_ROOT", storage_root)
    monkeypatch.setattr(settings, "STORAGE_ROOT", storage_root)
    monkeypatch.setattr(settings, "STORAGE_BACKEND", "local")

    engine = create_engine(pg_url, future=True)
    Base.metadata.create_all(engine)
    PgSession = sessionmaker(bind=engine, expire_on_commit=False)
    storage = image_storage_service.get_storage()

    try:
        # Run 6 rounds of overlapping service-level operations passing {k_low, k_high}
        # in opposite input orders: delete_user_image([k_high, k_low]) vs
        # cleanup_expired_guest_jobs([k_low, k_high]).
        for idx in range(6):
            k_low = f"guests/a-{idx}-{uuid.uuid4()}/input.png"
            k_high = f"users/z-{idx}-{uuid.uuid4()}/processed.png"
            uid = uuid.uuid4()
            img_id = uuid.uuid4()
            storage.save_bytes(k_low, b"low", content_type="image/png")
            storage.save_bytes(k_high, b"high", content_type="image/png")

            with PgSession() as db:
                db.add(User(id=uid, email=f"dl-{uid}@example.com", name="DL", password_hash="h", is_active=True))
                db.flush()
                # ImageRecord passes [original=k_high, processed=k_low] (reverse lexicographic)
                db.add(
                    ImageRecord(
                        id=img_id,
                        user_id=uid,
                        original_filename="dl.png",
                        original_storage_key=k_high,
                        processed_storage_key=k_low,
                        content_type="image/png",
                        size_bytes=4,
                        model_used="inspyrenet",
                    )
                )
                # Expired guest job passes [input=k_low, processed=k_high] (forward lexicographic)
                db.add(
                    ProcessingJob(
                        user_id=None,
                        access_token_hash=uuid.uuid4().hex + uuid.uuid4().hex,
                        original_filename="dl-guest.png",
                        content_type="image/png",
                        size_bytes=4,
                        input_storage_key=k_low,
                        processed_storage_key=k_high,
                        model_name="inspyrenet",
                        status="completed",
                        expires_at=datetime.now(timezone.utc) - timedelta(minutes=10),
                    )
                )
                db.commit()

            barrier = threading.Barrier(2)

            def _op_image_delete():
                with PgSession() as db_img:
                    barrier.wait(timeout=5)
                    return delete_user_image(db_img, uid, img_id)

            def _op_guest_cleanup():
                with PgSession() as db_gst:
                    barrier.wait(timeout=5)
                    return cleanup_expired_guest_jobs(db_gst)

            with ThreadPoolExecutor(max_workers=2) as pool:
                f1 = pool.submit(_op_image_delete)
                f2 = pool.submit(_op_guest_cleanup)
                assert f1.result(timeout=10) is True
                assert f2.result(timeout=10) >= 0

            assert storage.exists(k_low) is False
            assert storage.exists(k_high) is False
    finally:
        engine.dispose()
