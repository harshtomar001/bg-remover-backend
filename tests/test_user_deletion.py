from types import SimpleNamespace
from unittest.mock import Mock, call
from uuid import uuid4

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.api.dependencies import get_current_user
from app.api.routes import users as users_route
from app.core.config import settings
from app.db.database import get_db
from app.services import image_storage_service, user_service
from app.services.image_storage_service import StorageError


def test_delete_user_assets_removes_images_and_staged_jobs(monkeypatch):
    user_id = uuid4()
    storage = Mock()
    storage.delete_prefix.side_effect = [True, True]
    monkeypatch.setattr(image_storage_service, "get_storage", lambda: storage)

    assert image_storage_service.delete_user_assets(user_id) is True
    assert storage.delete_prefix.call_args_list == [
        call(f"users/{user_id}"),
        call(f"jobs/{user_id}"),
    ]


def test_delete_account_removes_storage_before_database_row(monkeypatch):
    user = SimpleNamespace(id=uuid4())
    operations = []
    db = Mock()
    db.delete.side_effect = lambda _user: operations.append("database")
    monkeypatch.setattr(user_service, "get_locked_active_user", lambda _db, _id: user)
    monkeypatch.setattr(
        user_service,
        "delete_user_assets",
        lambda user_id: operations.append(("storage", user_id)),
    )

    user_service.delete_user_account(db, user)

    assert operations == [("storage", user.id), "database"]
    db.commit.assert_called_once()


def test_delete_account_keeps_database_row_when_storage_cleanup_fails(monkeypatch):
    user = SimpleNamespace(id=uuid4())
    db = Mock()
    monkeypatch.setattr(
        user_service,
        "delete_user_assets",
        Mock(side_effect=StorageError("storage unavailable")),
    )

    with pytest.raises(StorageError):
        user_service.delete_user_account(db, user)

    db.delete.assert_not_called()
    db.commit.assert_not_called()


def test_account_delete_returns_service_unavailable_on_storage_failure(monkeypatch):
    app = FastAPI()
    app.include_router(users_route.router)
    app.dependency_overrides[get_db] = lambda: object()
    app.dependency_overrides[get_current_user] = lambda: SimpleNamespace(id=uuid4())
    monkeypatch.setattr(
        users_route,
        "delete_user_account",
        Mock(side_effect=StorageError("storage unavailable")),
    )

    try:
        with TestClient(app) as client:
            response = client.delete("/users/me")
    finally:
        app.dependency_overrides.clear()

    assert response.status_code == 503
    assert response.json() == {"detail": "Storage service temporarily unavailable."}
