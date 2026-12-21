from importlib import import_module
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from pydantic import ValidationError

from app.core.config import Settings
from app.services import birefnet_arch
from app.services.inspyrenet_service import InSPyReNetService
from app.services.model_integrity import (
    ArtifactSpec,
    ModelIntegrityError,
    verify_artifact_spec,
    verify_model_artifacts,
)


@pytest.mark.parametrize(
    ("module_name", "service_name", "expected_model_key"),
    [
        ("app.services.birefnet_service", "BiRefNetService", "birefnet"),
        ("app.services.birefnet_hr_service", "BiRefNetHRService", "birefnet_hr"),
    ],
)
def test_birefnet_uses_owned_architecture_local_safetensors_without_trust_remote_code(
    module_name,
    service_name,
    expected_model_key,
    monkeypatch,
    tmp_path,
):
    module = import_module(module_name)
    assert not hasattr(module, "AutoModelForImageSegmentation")

    model = Mock()
    from_pretrained = Mock(return_value=model)
    verify_mock = Mock()
    device = module.torch.device("cpu")

    monkeypatch.setattr(module, "MODEL_DIR", tmp_path)
    monkeypatch.setattr(module, "resolve_torch_device", lambda: device)
    monkeypatch.setattr(module, "get_device_diagnostics", lambda _device: {})
    monkeypatch.setattr(module, "verify_model_artifacts", verify_mock)
    monkeypatch.setattr(module.settings, "MODEL_INTEGRITY_CHECK_ENABLED", True)
    monkeypatch.setattr(
        module,
        "BiRefNet",
        SimpleNamespace(from_pretrained=from_pretrained),
    )

    service = getattr(module, service_name)()
    service.load_model()

    verify_mock.assert_called_once_with(expected_model_key, tmp_path.parent)
    from_pretrained.assert_called_once_with(
        str(tmp_path),
        local_files_only=True,
        use_safetensors=True,
    )
    assert "trust_remote_code" not in from_pretrained.call_args.kwargs
    model.to.assert_called_once_with(device)
    model.eval.assert_called_once_with()


def test_birefnet_arch_disables_torch_load_helper():
    with pytest.raises(RuntimeError, match="Unsafe torch.load backbone loading is disabled"):
        birefnet_arch.load_weights(Mock(), "swin_v1_l")


def test_artifact_integrity_verification_catches_missing_size_and_hash_mismatch(tmp_path):
    sample = tmp_path / "model.safetensors"
    sample.write_bytes(b"hello-world")

    with pytest.raises(ModelIntegrityError, match="missing"):
        verify_artifact_spec(tmp_path, ArtifactSpec("missing.bin", 5, "0" * 64))

    with pytest.raises(ModelIntegrityError, match="size mismatch"):
        verify_artifact_spec(tmp_path, ArtifactSpec("model.safetensors", 999, "0" * 64))

    with pytest.raises(ModelIntegrityError, match="SHA-256 mismatch"):
        verify_artifact_spec(tmp_path, ArtifactSpec("model.safetensors", 11, "0" * 64))

    import hashlib

    valid_sha = hashlib.sha256(b"hello-world").hexdigest()
    verify_artifact_spec(tmp_path, ArtifactSpec("model.safetensors", 11, valid_sha))

    with pytest.raises(ModelIntegrityError, match="No integrity manifest"):
        verify_model_artifacts("unknown_model", tmp_path)

    empty = tmp_path / "empty.bin"
    empty.write_bytes(b"")
    with pytest.raises(ModelIntegrityError, match="size mismatch"):
        verify_artifact_spec(tmp_path, ArtifactSpec("empty.bin", 11, valid_sha))

    # Path traversal outside models_root must fail closed
    with pytest.raises(ModelIntegrityError, match="escapes models root"):
        verify_artifact_spec(tmp_path, ArtifactSpec("../outside.bin", 1, "0" * 64))


def test_symlink_artifact_rejected_if_supported(tmp_path):
    target = tmp_path / "real.bin"
    target.write_bytes(b"abc")
    link = tmp_path / "link.bin"
    try:
        link.symlink_to(target)
    except OSError:
        pytest.skip("Symlink creation requires elevated privileges on this Windows host")

    import hashlib

    sha = hashlib.sha256(b"abc").hexdigest()
    with pytest.raises(ModelIntegrityError, match="Symlink"):
        verify_artifact_spec(tmp_path, ArtifactSpec("link.bin", 3, sha))


def test_inspyrenet_integrity_fails_closed_before_remover(monkeypatch, tmp_path):
    inspy_dir = tmp_path / "InSPyReNet"
    inspy_dir.mkdir(parents=True, exist_ok=True)
    ckpt = inspy_dir / "ckpt_base.pth"
    ckpt.write_bytes(b"tampered")
    remover_mock = Mock()

    import app.services.inspyrenet_service as inspy_mod

    monkeypatch.setattr(inspy_mod, "MODEL_CHECKPOINT", ckpt)
    monkeypatch.setattr(inspy_mod, "Remover", remover_mock)
    monkeypatch.setattr(inspy_mod.settings, "MODEL_INTEGRITY_CHECK_ENABLED", True)

    svc = InSPyReNetService()
    with pytest.raises(ModelIntegrityError):
        svc.load_model()
    remover_mock.assert_not_called()


def test_production_forbids_disabling_model_integrity_check():
    dev_cfg = Settings(
        DB_PASSWORD="pw",
        JWT_SECRET_KEY="jwt",
        ENVIRONMENT="development",
        MODEL_INTEGRITY_CHECK_ENABLED=False,
        _env_file=None,
    )
    assert dev_cfg.MODEL_INTEGRITY_CHECK_ENABLED is False

    with pytest.raises(ValidationError, match="MODEL_INTEGRITY_CHECK_ENABLED"):
        Settings(
            DB_PASSWORD="pw",
            JWT_SECRET_KEY="jwt",
            ENVIRONMENT="production",
            MODEL_INTEGRITY_CHECK_ENABLED=False,
            _env_file=None,
        )
