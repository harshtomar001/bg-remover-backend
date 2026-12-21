"""FE-29 deterministic barrier tests for writer/deletion per-object advisory lock coordination."""

from __future__ import annotations

import os
import threading
import uuid
from concurrent.futures import ThreadPoolExecutor

import pytest
from sqlalchemy import create_engine, select
from sqlalchemy.orm import sessionmaker

from app.core.config import settings
from app.db.database import Base
from app.models.image import Image as ImageRecord
from app.models.user import User
from app.services import image_storage_service
from app.services.storage_coordination import (
    acquire_storage_key_locks,
    storage_key_lock_id,
    try_acquire_storage_key_lock,
)
from app.services.storage_orphan_service import cleanup_orphaned_storage_objects
from app.services.user_service import delete_user_account


def _get_pg_session_factory(pg_url: str):
    engine = create_engine(pg_url, future=True)
    Base.metadata.create_all(engine)
    return engine, sessionmaker(bind=engine, expire_on_commit=False)


def test_storage_key_lock_id_is_deterministic_and_sorted():
    k1 = "users/u1/processed/a.png"
    k2 = "users/u1/originals/b.png"
    assert storage_key_lock_id(k1) == storage_key_lock_id(k1)
    assert storage_key_lock_id(k1) >= 0
    assert storage_key_lock_id(k1) != storage_key_lock_id(k2)


def test_fe29_scenarios_a_through_e_on_live_postgres(tmp_path, monkeypatch):
    pg_url = os.getenv("FE14_TEST_POSTGRES_URL")
    if not pg_url:
        pytest.skip("FE14_TEST_POSTGRES_URL not set; skipping FE-29 live PostgreSQL coordination tests")

    storage_root = tmp_path / "fe29_storage"
    storage_root.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(image_storage_service, "STORAGE_ROOT", storage_root)
    monkeypatch.setattr(settings, "STORAGE_ROOT", storage_root)
    monkeypatch.setattr(settings, "STORAGE_BACKEND", "local")
    monkeypatch.setattr(settings, "ORPHAN_STORAGE_CLEANUP_ENABLED", True)

    engine, PgSession = _get_pg_session_factory(pg_url)
    storage = image_storage_service.get_storage()

    try:
        # ------------------------------------------------------------------
        # Scenario A: Writer wins the lock -> cleanup skips & preserves
        # ------------------------------------------------------------------
        uid_a = uuid.uuid4()
        key_a = f"users/{uid_a}/processed/{uuid.uuid4()}.png"
        writer_locked = threading.Event()
        allow_writer_commit = threading.Event()

        def _writer_a():
            with PgSession() as db_w:
                db_w.add(
                    User(
                        id=uid_a,
                        email=f"a-{uid_a}@example.com",
                        name="User A",
                        password_hash="hashed",
                        is_active=True,
                    )
                )
                db_w.commit()

                acquire_storage_key_locks(db_w, [key_a])
                storage.save_bytes(key_a, b"writer-a-png", content_type="image/png")
                writer_locked.set()
                assert allow_writer_commit.wait(timeout=10)
                db_w.add(
                    ImageRecord(
                        user_id=uid_a,
                        original_filename="a.png",
                        original_storage_key=f"users/{uid_a}/originals/a.png",
                        processed_storage_key=key_a,
                        content_type="image/png",
                        size_bytes=12,
                        model_used="inspyrenet",
                    )
                )
                db_w.commit()

        with ThreadPoolExecutor(max_workers=1) as pool:
            fut_a = pool.submit(_writer_a)
            assert writer_locked.wait(timeout=10)

            with PgSession() as db_c:
                res_while_locked = cleanup_orphaned_storage_objects(db_c, grace_seconds=0, dry_run=False)
                assert res_while_locked["deleted"] == 0
                assert res_while_locked["skipped_active"] >= 1

            allow_writer_commit.set()
            fut_a.result(timeout=10)

        with PgSession() as db_c2:
            res_after_commit = cleanup_orphaned_storage_objects(db_c2, grace_seconds=0, dry_run=False)
            assert res_after_commit["deleted"] == 0
            assert storage.exists(key_a) is True

        # ------------------------------------------------------------------
        # Scenario B: Cleanup wins the lock -> writer blocks -> writes valid object
        # ------------------------------------------------------------------
        uid_b = uuid.uuid4()
        key_b = f"users/{uid_b}/processed/{uuid.uuid4()}.png"
        storage.save_bytes(key_b, b"stale-orphan-b", content_type="image/png")
        with PgSession() as db_b_init:
            db_b_init.add(
                User(
                    id=uid_b,
                    email=f"b-{uid_b}@example.com",
                    name="User B",
                    password_hash="hashed",
                    is_active=True,
                )
            )
            db_b_init.commit()

        cleanup_holding_lock = threading.Event()
        allow_cleanup_finish = threading.Event()
        writer_acquired = threading.Event()

        def _cleanup_b():
            with PgSession() as db_cl:
                assert try_acquire_storage_key_lock(db_cl, key_b) is True
                cleanup_holding_lock.set()
                assert allow_cleanup_finish.wait(timeout=10)
                storage.delete_object(key_b)
                db_cl.commit()

        def _writer_b():
            assert cleanup_holding_lock.wait(timeout=10)
            with PgSession() as db_wb:
                acquire_storage_key_locks(db_wb, [key_b])
                writer_acquired.set()
                storage.save_bytes(key_b, b"fresh-writer-b", content_type="image/png")
                db_wb.add(
                    ImageRecord(
                        user_id=uid_b,
                        original_filename="b.png",
                        original_storage_key=f"users/{uid_b}/originals/b.png",
                        processed_storage_key=key_b,
                        content_type="image/png",
                        size_bytes=14,
                        model_used="inspyrenet",
                    )
                )
                db_wb.commit()

        with ThreadPoolExecutor(max_workers=2) as pool:
            fc = pool.submit(_cleanup_b)
            fw = pool.submit(_writer_b)
            assert cleanup_holding_lock.wait(timeout=10)
            # Writer must still be blocked while cleanup holds the per-object lock
            assert writer_acquired.wait(timeout=0.3) is False
            allow_cleanup_finish.set()
            fc.result(timeout=10)
            fw.result(timeout=10)

        assert storage.read_bytes(key_b) == b"fresh-writer-b"

        # ------------------------------------------------------------------
        # Scenario C: Writer fails -> rollback releases lock -> cleanup removes orphan
        # ------------------------------------------------------------------
        key_c = f"guests/{uuid.uuid4()}/processed.png"
        with PgSession() as db_fail:
            acquire_storage_key_locks(db_fail, [key_c])
            storage.save_bytes(key_c, b"failed-write-c", content_type="image/png")
            db_fail.rollback()

        with PgSession() as db_clean_c:
            res_c = cleanup_orphaned_storage_objects(db_clean_c, grace_seconds=0, dry_run=False)
            assert res_c["deleted"] >= 1
            assert storage.exists(key_c) is False

        # ------------------------------------------------------------------
        # Scenario D & E: Concurrent account deletion + cleanup runner serialization
        # ------------------------------------------------------------------
        with PgSession() as db_del:
            user_a = db_del.scalar(select(User).where(User.id == uid_a))
            assert user_a is not None
            delete_user_account(db_del, user_a)

        with PgSession() as db_final:
            res_d1 = cleanup_orphaned_storage_objects(db_final, grace_seconds=0, dry_run=False)
            res_d2 = cleanup_orphaned_storage_objects(db_final, grace_seconds=0, dry_run=False)
            assert res_d2["deleted"] == 0
    finally:
        engine.dispose()
