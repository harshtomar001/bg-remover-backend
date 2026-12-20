import os
import threading
import time
from uuid import uuid4

import pytest
from sqlalchemy import create_engine, select, text
from sqlalchemy.engine import make_url
from sqlalchemy.orm import sessionmaker

from app.db.database import Base
from app.models import Image, PasswordResetToken, ProcessingJob, RefreshSession, User  # noqa: F401
from app.services import job_service, user_service
from app.services.user_service import UserUnavailableError
from app.services import image_service


@pytest.fixture
def postgres_factory():
    database_url = os.environ.get("FE14_TEST_POSTGRES_URL")
    if not database_url:
        pytest.skip("Set FE14_TEST_POSTGRES_URL to an isolated local PostgreSQL database.")

    url = make_url(database_url)
    if url.host not in {"localhost", "127.0.0.1", "::1"}:
        pytest.fail("FE14_TEST_POSTGRES_URL must point to loopback PostgreSQL.")
    if not url.database or "test" not in url.database.lower():
        pytest.fail("FE14_TEST_POSTGRES_URL must name a dedicated test database.")

    engine = create_engine(url, pool_size=5, max_overflow=0)
    Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine, expire_on_commit=False)
    try:
        yield factory
    finally:
        Base.metadata.drop_all(engine)
        engine.dispose()


def _create_user(factory):
    with factory() as db:
        user = User(
            id=uuid4(),
            name="Lock Test",
            email=f"{uuid4()}@example.test",
            password_hash="test-hash",
            is_active=True,
        )
        db.add(user)
        db.commit()
        return user.id


def _wait_for_lock_wait(factory, pid):
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        with factory() as db:
            waiting = db.execute(
                text("SELECT wait_event_type = 'Lock' FROM pg_stat_activity WHERE pid = :pid"),
                {"pid": pid},
            ).scalar_one_or_none()
        if waiting:
            return True
        time.sleep(0.05)
    return False


def test_deletion_waits_for_inflight_staging_write(postgres_factory, monkeypatch):
    user_id = _create_user(postgres_factory)
    write_started = threading.Event()
    allow_write_to_finish = threading.Event()
    cleanup_started = threading.Event()
    deletion_pid = []
    deletion_ready = threading.Event()
    errors = []

    def save_image(*_args, **_kwargs):
        write_started.set()
        if not allow_write_to_finish.wait(10):
            raise TimeoutError("Timed out waiting to finish the test storage write.")

    monkeypatch.setattr(job_service, "save_image", save_image)
    monkeypatch.setattr(
        user_service,
        "delete_user_assets",
        lambda _user_id: cleanup_started.set() or True,
    )

    def stage():
        try:
            with postgres_factory() as db:
                job_service.stage_and_create_job(
                    db,
                    user_id=user_id,
                    original_filename="staged.png",
                    image_bytes=b"test-image",
                    content_type="image/png",
                    model_name="inspyrenet",
                )
        except Exception as exc:
            errors.append(exc)

    def delete():
        try:
            with postgres_factory() as db:
                deletion_pid.append(db.execute(text("SELECT pg_backend_pid()")).scalar_one())
                user = db.get(User, user_id)
                deletion_ready.set()
                user_service.delete_user_account(db, user)
        except Exception as exc:
            errors.append(exc)

    stage_thread = threading.Thread(target=stage)
    delete_thread = threading.Thread(target=delete)
    stage_thread.start()
    assert write_started.wait(5)
    delete_thread.start()
    assert deletion_ready.wait(5)
    assert _wait_for_lock_wait(postgres_factory, deletion_pid[0])
    assert not cleanup_started.is_set()

    allow_write_to_finish.set()
    stage_thread.join(10)
    delete_thread.join(10)
    assert not stage_thread.is_alive() and not delete_thread.is_alive()
    assert errors == []
    assert cleanup_started.is_set()
    with postgres_factory() as db:
        assert db.get(User, user_id) is None
        assert db.scalar(select(ProcessingJob).where(ProcessingJob.user_id == user_id)) is None


def test_staging_after_deletion_lock_is_rejected_without_storage_write(postgres_factory, monkeypatch):
    user_id = _create_user(postgres_factory)
    cleanup_started = threading.Event()
    allow_delete_to_finish = threading.Event()
    storage_writes = []
    deletion_errors = []
    staging_errors = []
    staging_pid = []
    staging_ready = threading.Event()

    def delete_assets(_user_id):
        cleanup_started.set()
        if not allow_delete_to_finish.wait(10):
            raise TimeoutError("Timed out waiting to finish the test cleanup.")
        return True

    monkeypatch.setattr(user_service, "delete_user_assets", delete_assets)
    monkeypatch.setattr(job_service, "save_image", lambda *args, **kwargs: storage_writes.append(args))

    def delete():
        try:
            with postgres_factory() as db:
                user = db.get(User, user_id)
                user_service.delete_user_account(db, user)
        except Exception as exc:
            deletion_errors.append(exc)

    def stage():
        try:
            with postgres_factory() as db:
                staging_pid.append(db.execute(text("SELECT pg_backend_pid()")).scalar_one())
                staging_ready.set()
                job_service.stage_and_create_job(
                    db,
                    user_id=user_id,
                    original_filename="late.png",
                    image_bytes=b"test-image",
                    content_type="image/png",
                    model_name="inspyrenet",
                )
        except Exception as exc:
            staging_errors.append(exc)

    delete_thread = threading.Thread(target=delete)
    stage_thread = threading.Thread(target=stage)
    delete_thread.start()
    assert cleanup_started.wait(5)
    stage_thread.start()
    assert staging_ready.wait(5)
    assert _wait_for_lock_wait(postgres_factory, staging_pid[0])
    assert storage_writes == []

    allow_delete_to_finish.set()
    delete_thread.join(10)
    stage_thread.join(10)
    assert not delete_thread.is_alive() and not stage_thread.is_alive()
    assert deletion_errors == []
    assert len(staging_errors) == 1
    assert isinstance(staging_errors[0], UserUnavailableError)
    assert storage_writes == []


def test_worker_result_after_account_deletion_is_rejected_before_storage_write(
    postgres_factory,
    monkeypatch,
):
    user_id = _create_user(postgres_factory)
    with postgres_factory() as db:
        user_service.delete_user_account(db, db.get(User, user_id))

    storage_writes = []
    monkeypatch.setattr(image_service, "save_image", lambda *args, **kwargs: storage_writes.append(args))
    with postgres_factory() as db, pytest.raises(UserUnavailableError):
        image_service.save_completed_image(
            db,
            user_id,
            "completed.png",
            b"original",
            b"processed",
            "image/png",
        )
    assert storage_writes == []
