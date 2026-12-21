import io
import uuid
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
import torch
from fastapi.testclient import TestClient
from PIL import Image
from pydantic import ValidationError
from sqlalchemy import create_engine, select
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.api.dependencies import get_optional_current_user
from app.api.routes import remove_background as remove_bg_route
from app.core.config import Settings, settings
from app.core.device import DeviceConfigurationError, resolve_torch_device
from app.db.database import Base, get_db
from app.main import app as main_app
from app.models.processing_job import ProcessingJob
from app.services import image_storage_service
from app.services.birefnet_hr_service import BiRefNetHRService
from app.services.birefnet_service import BiRefNetService
from app.services.inspyrenet_service import InSPyReNetService
from app.worker import tasks as worker_tasks


def _make_png_bytes(width: int = 16, height: int = 16) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", (width, height), color=(50, 100, 150)).save(buf, format="PNG")
    return buf.getvalue()


@pytest.fixture
def isolated_env(tmp_path, monkeypatch):
    storage_root = tmp_path / "storage"
    storage_root.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(image_storage_service, "STORAGE_ROOT", storage_root)
    monkeypatch.setattr(settings, "STORAGE_ROOT", storage_root)

    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Base.metadata.create_all(engine)
    SessionFactory = sessionmaker(bind=engine, expire_on_commit=False)
    monkeypatch.setattr(worker_tasks, "SessionLocal", SessionFactory)

    def _override_get_db():
        db = SessionFactory()
        try:
            yield db
        finally:
            db.close()

    main_app.dependency_overrides[get_db] = _override_get_db
    yield SessionFactory
    main_app.dependency_overrides.clear()
    Base.metadata.drop_all(engine)
    engine.dispose()


# --------------------------------------------------
# 1. Device Selection Tests
# --------------------------------------------------


def test_ai_device_auto_selects_cuda_when_available(monkeypatch):
    monkeypatch.setattr(torch.cuda, "is_available", lambda: True)
    device = resolve_torch_device("auto")
    assert device == torch.device("cuda:0")


def test_ai_device_auto_selects_cpu_when_cuda_unavailable(monkeypatch):
    monkeypatch.setattr(torch.cuda, "is_available", lambda: False)
    device = resolve_torch_device("auto")
    assert device == torch.device("cpu")


def test_ai_device_explicit_cpu_ignores_cuda_availability(monkeypatch):
    monkeypatch.setattr(torch.cuda, "is_available", lambda: True)
    device = resolve_torch_device("cpu")
    assert device == torch.device("cpu")


def test_ai_device_explicit_cuda_fails_clearly_when_unavailable(monkeypatch):
    monkeypatch.setattr(torch.cuda, "is_available", lambda: False)
    with pytest.raises(DeviceConfigurationError, match="CUDA is not available"):
        resolve_torch_device("cuda")


def test_invalid_ai_device_rejected():
    with pytest.raises(DeviceConfigurationError, match="Invalid AI_DEVICE"):
        resolve_torch_device("tpu")

    with pytest.raises(ValidationError):
        Settings(
            DB_PASSWORD="secret",
            JWT_SECRET_KEY="secret",
            AI_DEVICE="tpu",  # type: ignore[arg-type]
        )


# --------------------------------------------------
# 2. Model Selection & Persistence Tests
# --------------------------------------------------


def test_default_model_is_inspyrenet():
    assert settings.DEFAULT_REMOVAL_MODEL == "inspyrenet"


@pytest.mark.parametrize(
    "query_model,expected_model",
    [
        (None, "inspyrenet"),
        ("inspyrenet", "inspyrenet"),
        ("birefnet", "birefnet"),
        ("birefnet_hr", "birefnet_hr"),
    ],
)
def test_model_selection_persisted_in_job(isolated_env, monkeypatch, query_model, expected_model):
    SessionFactory = isolated_env
    monkeypatch.setattr(settings, "ALLOWED_REMOVAL_MODELS", "inspyrenet,birefnet,birefnet_hr")
    monkeypatch.setattr(
        remove_bg_route.process_background_removal,
        "apply_async",
        lambda args, task_id: SimpleNamespace(id=task_id),
    )
    main_app.dependency_overrides[get_optional_current_user] = lambda: None

    url = "/api/v1/remove-background" if query_model is None else f"/api/v1/remove-background?model={query_model}"
    with TestClient(main_app) as client:
        resp = client.post(url, files={"file": ("test.png", _make_png_bytes(), "image/png")})

    assert resp.status_code == 202
    job_id = uuid.UUID(resp.json()["job_id"])
    with SessionFactory() as db:
        job = db.scalar(select(ProcessingJob).where(ProcessingJob.id == job_id))
        assert job is not None
        assert job.model_name == expected_model


def test_invalid_model_identifier_rejected_with_422(isolated_env, monkeypatch):
    apply_mock = MagicMock()
    monkeypatch.setattr(remove_bg_route.process_background_removal, "apply_async", apply_mock)
    main_app.dependency_overrides[get_optional_current_user] = lambda: None

    with TestClient(main_app) as client:
        resp = client.post(
            "/api/v1/remove-background?model=unknown_model",
            files={"file": ("test.png", _make_png_bytes(), "image/png")},
        )

    assert resp.status_code == 422
    apply_mock.assert_not_called()


# --------------------------------------------------
# 3. Worker Lifecycle & Model Switching Tests
# --------------------------------------------------


class _TrackingModel:
    def __init__(self, name: str):
        self.name = name
        self.loads = 0
        self.unloads = 0
        self.infers = 0

    def load_model(self):
        self.loads += 1

    def unload_model(self):
        self.unloads += 1

    def remove_background(self, image: Image.Image) -> Image.Image:
        self.infers += 1
        return Image.new("RGBA", image.size, color=(10, 20, 30, 128))


def test_worker_loads_once_reuses_and_unloads_on_switch(isolated_env, monkeypatch):
    SessionFactory = isolated_env
    models = {
        "inspyrenet": _TrackingModel("inspyrenet"),
        "birefnet": _TrackingModel("birefnet"),
    }
    monkeypatch.setattr(settings, "ALLOWED_REMOVAL_MODELS", "inspyrenet,birefnet,birefnet_hr")
    monkeypatch.setattr(worker_tasks, "_loaded_models", set())
    monkeypatch.setattr(worker_tasks.model_manager, "get_model", lambda name: models[name])
    monkeypatch.setattr(
        remove_bg_route.process_background_removal,
        "apply_async",
        lambda args, task_id: SimpleNamespace(id=task_id),
    )
    main_app.dependency_overrides[get_optional_current_user] = lambda: None

    with TestClient(main_app) as client:
        j1 = client.post("/api/v1/remove-background", files={"file": ("1.png", _make_png_bytes(), "image/png")}).json()
        j2 = client.post("/api/v1/remove-background", files={"file": ("2.png", _make_png_bytes(), "image/png")}).json()
        j3 = client.post("/api/v1/remove-background?model=birefnet", files={"file": ("3.png", _make_png_bytes(), "image/png")}).json()

    worker_tasks.process_background_removal.run(j1["job_id"])
    worker_tasks.process_background_removal.run(j2["job_id"])
    assert models["inspyrenet"].loads == 1
    assert models["inspyrenet"].infers == 2
    assert models["inspyrenet"].unloads == 0

    worker_tasks.process_background_removal.run(j3["job_id"])
    assert models["inspyrenet"].unloads == 1
    assert models["birefnet"].loads == 1
    assert models["birefnet"].infers == 1

    with SessionFactory() as db:
        job3 = db.scalar(select(ProcessingJob).where(ProcessingJob.id == uuid.UUID(j3["job_id"])))
        assert job3.status == "completed"
        assert job3.model_name == "birefnet"


def test_worker_device_configuration_error_marks_failed_without_retry(isolated_env, monkeypatch):
    SessionFactory = isolated_env
    monkeypatch.setattr(settings, "ALLOWED_REMOVAL_MODELS", "inspyrenet,birefnet,birefnet_hr")
    monkeypatch.setattr(worker_tasks, "_loaded_models", set())
    monkeypatch.setattr(settings, "AI_DEVICE", "cuda")
    monkeypatch.setattr(torch.cuda, "is_available", lambda: False)
    monkeypatch.setattr(
        remove_bg_route.process_background_removal,
        "apply_async",
        lambda args, task_id: SimpleNamespace(id=task_id),
    )
    main_app.dependency_overrides[get_optional_current_user] = lambda: None

    with TestClient(main_app) as client:
        sub = client.post("/api/v1/remove-background", files={"file": ("1.png", _make_png_bytes(), "image/png")}).json()

    retry_mock = MagicMock(side_effect=AssertionError("DeviceConfigurationError must not retry"))
    monkeypatch.setattr(worker_tasks.process_background_removal, "retry", retry_mock)

    res = worker_tasks.process_background_removal.run(sub["job_id"])
    assert res["status"] == "failed"
    retry_mock.assert_not_called()

    with SessionFactory() as db:
        job = db.scalar(select(ProcessingJob).where(ProcessingJob.id == uuid.UUID(sub["job_id"])))
        assert job.status == "failed"


# --------------------------------------------------
# 4. Model-Specific CUDA Placement Tests (Mocked CUDA)
# --------------------------------------------------


def test_inspyrenet_service_uses_cuda_when_available(monkeypatch):
    monkeypatch.setattr(settings, "AI_DEVICE", "auto")
    monkeypatch.setattr(torch.cuda, "is_available", lambda: True)
    monkeypatch.setattr(torch.cuda, "get_device_name", lambda _idx=0: "Mock NVIDIA GPU")
    monkeypatch.setattr(torch.cuda, "empty_cache", lambda: None)

    service = InSPyReNetService()
    mock_remover = MagicMock()
    mock_remover.process.return_value = Image.new("L", (20, 10), color=128)
    constructor_mock = MagicMock(return_value=mock_remover)

    monkeypatch.setattr("app.services.inspyrenet_service.Remover", constructor_mock)
    monkeypatch.setattr("app.services.inspyrenet_service.MODEL_CHECKPOINT", MagicMock(exists=lambda: True))
    monkeypatch.setattr("app.services.inspyrenet_service.verify_model_artifacts", lambda *_a, **_kw: None)

    service.load_model()
    assert service.device == "cuda:0"
    assert constructor_mock.call_args.kwargs["device"] == "cuda:0"

    mask = service.predict_mask(Image.new("RGB", (20, 10)))
    assert mask.mode == "L"
    assert mask.size == (20, 10)

    service.unload_model()
    assert service.model is None


def test_birefnet_and_hr_services_move_model_and_inputs_to_cuda(monkeypatch):
    monkeypatch.setattr(settings, "AI_DEVICE", "cuda")
    monkeypatch.setattr(torch.cuda, "is_available", lambda: True)
    monkeypatch.setattr(torch.cuda, "get_device_name", lambda _idx=0: "Mock NVIDIA GPU")
    monkeypatch.setattr(torch.cuda, "empty_cache", lambda: None)

    # Avoid moving real tensor to non-existent CUDA device in CPU PyTorch wheel
    original_to = torch.Tensor.to
    moved_devices = []

    def _fake_tensor_to(self, *args, **kwargs):
        if args and isinstance(args[0], torch.device):
            moved_devices.append(args[0])
            return self
        return original_to(self, *args, **kwargs)

    monkeypatch.setattr(torch.Tensor, "to", _fake_tensor_to)

    for service_cls, module_path in [
        (BiRefNetService, "app.services.birefnet_service"),
        (BiRefNetHRService, "app.services.birefnet_hr_service"),
    ]:
        moved_devices.clear()
        service = service_cls()
        fake_model = MagicMock()
        fake_model.return_value = [torch.zeros((1, 1, 8, 8))]

        monkeypatch.setattr(
            f"{module_path}.BiRefNet.from_pretrained",
            lambda *_a, **_kw: fake_model,
        )
        monkeypatch.setattr(f"{module_path}.verify_model_artifacts", lambda *_a, **_kw: None)
        monkeypatch.setattr(f"{module_path}.MODEL_DIR", MagicMock(exists=lambda: True))

        service.load_model()
        fake_model.to.assert_called_once_with(torch.device("cuda:0"))
        fake_model.eval.assert_called_once()

        img = Image.new("RGB", (24, 16))
        mask = service.predict(img) if hasattr(service, "predict") else service.predict_mask(img)
        assert mask.mode == "L"
        assert mask.size == (24, 16)
        assert torch.device("cuda:0") in moved_devices

        service.unload_model()
        assert service.model is None


def test_disallowed_models_rejected_by_default_and_config_validated(isolated_env, monkeypatch):
    from pydantic import ValidationError
    from app.core.config import Settings
    from app.main import app, create_app
    from app.models.job_dispatch_outbox import JobDispatchOutbox
    from app.models.processing_job import ProcessingJob

    assert settings.ALLOWED_REMOVAL_MODEL_LIST == ["inspyrenet"]

    apply_mock = MagicMock(return_value=SimpleNamespace(id="task-allowed"))
    monkeypatch.setattr(
        remove_bg_route.process_background_removal,
        "apply_async",
        apply_mock,
    )
    stage_spy = MagicMock(wraps=remove_bg_route.stage_and_create_job)
    monkeypatch.setattr(remove_bg_route, "stage_and_create_job", stage_spy)

    with TestClient(app) as client:
        for blocked in ("birefnet", "birefnet_hr"):
            res = client.post(
                f"/api/v1/remove-background?model={blocked}",
                files={"file": ("test.png", _make_png_bytes(), "image/png")},
            )
            assert res.status_code == 400
            assert "not enabled" in res.json()["detail"]

        # Confirm zero side effects (no staging, no DB job, no outbox row, no Celery dispatch)
        assert stage_spy.call_count == 0
        assert apply_mock.call_count == 0
        with isolated_env() as db:
            assert db.query(ProcessingJob).count() == 0
            assert db.query(JobDispatchOutbox).count() == 0

        ok_default = client.post(
            "/api/v1/remove-background",
            files={"file": ("test.png", _make_png_bytes(), "image/png")},
        )
        assert ok_default.status_code == 202
        assert stage_spy.call_count == 1
        assert apply_mock.call_count == 1

    # Verify per-instance app.state.settings consistency
    custom_settings = Settings(
        _env_file=None,
        DB_PASSWORD="pw",
        JWT_SECRET_KEY="x" * 32,
        DEFAULT_REMOVAL_MODEL="inspyrenet",
        ALLOWED_REMOVAL_MODELS=" InSPyReNet , inspyrenet , birefnet ",
    )
    assert custom_settings.ALLOWED_REMOVAL_MODEL_LIST == ["inspyrenet", "birefnet"]
    custom_app = create_app(app_settings=custom_settings)
    with TestClient(custom_app) as custom_client:
        res_hr = custom_client.post(
            "/api/v1/remove-background?model=birefnet_hr",
            files={"file": ("test.png", _make_png_bytes(), "image/png")},
        )
        assert res_hr.status_code == 400

    with pytest.raises(ValidationError, match="DEFAULT_REMOVAL_MODEL"):
        Settings(
            _env_file=None,
            DB_PASSWORD="pw",
            JWT_SECRET_KEY="x" * 32,
            DEFAULT_REMOVAL_MODEL="birefnet",
            ALLOWED_REMOVAL_MODELS="inspyrenet",
        )

    with pytest.raises(ValidationError, match="ALLOWED_REMOVAL_MODELS"):
        Settings(
            _env_file=None,
            DB_PASSWORD="pw",
            JWT_SECRET_KEY="x" * 32,
            ALLOWED_REMOVAL_MODELS="",
        )

    with pytest.raises(ValidationError, match="empty entries"):
        Settings(
            _env_file=None,
            DB_PASSWORD="pw",
            JWT_SECRET_KEY="x" * 32,
            ALLOWED_REMOVAL_MODELS="inspyrenet,,birefnet",
        )

    with pytest.raises(ValidationError, match="Unsupported model"):
        Settings(
            _env_file=None,
            DB_PASSWORD="pw",
            JWT_SECRET_KEY="x" * 32,
            ALLOWED_REMOVAL_MODELS="inspyrenet,unknown_model",
        )
