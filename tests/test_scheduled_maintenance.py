from unittest.mock import MagicMock

import pytest

from app.core.config import settings
from app.worker.celery_app import celery_app
from app.worker import tasks as worker_tasks


def test_maintenance_and_inference_tasks_are_registered():
    import app.worker.tasks  # noqa: F401

    assert "app.worker.tasks.process_background_removal" in celery_app.tasks
    assert "app.worker.tasks.recover_stale_jobs_task" in celery_app.tasks
    assert "app.worker.tasks.cleanup_expired_guest_jobs_task" in celery_app.tasks


def test_celery_beat_schedule_contains_both_maintenance_tasks():
    schedule = celery_app.conf.beat_schedule

    assert "recover-stale-processing-jobs" in schedule
    assert schedule["recover-stale-processing-jobs"]["task"] == "app.worker.tasks.recover_stale_jobs_task"
    assert schedule["recover-stale-processing-jobs"]["schedule"] == float(
        settings.STALE_JOB_RECOVERY_INTERVAL_SECONDS
    )

    assert "cleanup-expired-guest-jobs" in schedule
    assert schedule["cleanup-expired-guest-jobs"]["task"] == "app.worker.tasks.cleanup_expired_guest_jobs_task"
    assert schedule["cleanup-expired-guest-jobs"]["schedule"] == float(
        settings.GUEST_CLEANUP_INTERVAL_SECONDS
    )

    assert celery_app.conf.timezone == settings.CELERY_BEAT_TIMEZONE
    assert celery_app.conf.enable_utc is True


def test_recover_stale_jobs_task_invokes_service_and_closes_session(monkeypatch):
    mock_db = MagicMock()
    monkeypatch.setattr(worker_tasks, "SessionLocal", lambda: mock_db)
    recover_mock = MagicMock(return_value=2)
    monkeypatch.setattr(worker_tasks, "recover_stale_processing_jobs", recover_mock)

    result = worker_tasks.recover_stale_jobs_task.run()

    assert result == {"recovered": 2}
    recover_mock.assert_called_once_with(mock_db)
    mock_db.rollback.assert_not_called()
    mock_db.close.assert_called_once()


def test_cleanup_expired_guest_jobs_task_invokes_service_and_closes_session(monkeypatch):
    mock_db = MagicMock()
    monkeypatch.setattr(worker_tasks, "SessionLocal", lambda: mock_db)
    cleanup_mock = MagicMock(return_value=3)
    monkeypatch.setattr(worker_tasks, "cleanup_expired_guest_jobs", cleanup_mock)

    result = worker_tasks.cleanup_expired_guest_jobs_task.run()

    assert result == {"cleaned": 3}
    cleanup_mock.assert_called_once_with(mock_db)
    mock_db.rollback.assert_not_called()
    mock_db.close.assert_called_once()


def test_recover_stale_jobs_task_rolls_back_and_closes_on_db_error(monkeypatch):
    mock_db = MagicMock()
    monkeypatch.setattr(worker_tasks, "SessionLocal", lambda: mock_db)
    monkeypatch.setattr(
        worker_tasks,
        "recover_stale_processing_jobs",
        MagicMock(side_effect=RuntimeError("DB connection lost")),
    )

    with pytest.raises(RuntimeError, match="DB connection lost"):
        worker_tasks.recover_stale_jobs_task.run()

    mock_db.rollback.assert_called_once()
    mock_db.close.assert_called_once()


def test_cleanup_expired_guest_jobs_task_rolls_back_and_closes_on_db_error(monkeypatch):
    mock_db = MagicMock()
    monkeypatch.setattr(worker_tasks, "SessionLocal", lambda: mock_db)
    monkeypatch.setattr(
        worker_tasks,
        "cleanup_expired_guest_jobs",
        MagicMock(side_effect=RuntimeError("DB timeout")),
    )

    with pytest.raises(RuntimeError, match="DB timeout"):
        worker_tasks.cleanup_expired_guest_jobs_task.run()

    mock_db.rollback.assert_called_once()
    mock_db.close.assert_called_once()


def test_repeated_maintenance_execution_is_safe(monkeypatch):
    sessions = [MagicMock(), MagicMock(), MagicMock(), MagicMock()]
    session_iter = iter(sessions)
    monkeypatch.setattr(worker_tasks, "SessionLocal", lambda: next(session_iter))
    monkeypatch.setattr(
        worker_tasks,
        "recover_stale_processing_jobs",
        MagicMock(side_effect=[1, 0]),
    )
    monkeypatch.setattr(
        worker_tasks,
        "cleanup_expired_guest_jobs",
        MagicMock(side_effect=[2, 0]),
    )

    assert worker_tasks.recover_stale_jobs_task.run() == {"recovered": 1}
    assert worker_tasks.recover_stale_jobs_task.run() == {"recovered": 0}
    assert worker_tasks.cleanup_expired_guest_jobs_task.run() == {"cleaned": 2}
    assert worker_tasks.cleanup_expired_guest_jobs_task.run() == {"cleaned": 0}
    assert all(s.close.call_count == 1 for s in sessions)
