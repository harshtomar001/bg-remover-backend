from importlib import import_module
from types import SimpleNamespace
from unittest.mock import Mock

import pytest


@pytest.mark.parametrize(
    ("module_name", "service_name"),
    [
        ("app.services.birefnet_service", "BiRefNetService"),
        ("app.services.birefnet_hr_service", "BiRefNetHRService"),
    ],
)
def test_birefnet_uses_local_safetensors_and_explicit_custom_code(
    module_name,
    service_name,
    monkeypatch,
    tmp_path,
):
    module = import_module(module_name)
    model = Mock()
    from_pretrained = Mock(return_value=model)
    device = module.torch.device("cpu")

    monkeypatch.setattr(module, "MODEL_DIR", tmp_path)
    monkeypatch.setattr(module, "resolve_torch_device", lambda: device)
    monkeypatch.setattr(module, "get_device_diagnostics", lambda _device: {})
    monkeypatch.setattr(
        module,
        "AutoModelForImageSegmentation",
        SimpleNamespace(from_pretrained=from_pretrained),
    )

    service = getattr(module, service_name)()
    service.load_model()

    from_pretrained.assert_called_once_with(
        str(tmp_path),
        trust_remote_code=True,
        local_files_only=True,
        use_safetensors=True,
    )
    model.to.assert_called_once_with(device)
    model.eval.assert_called_once_with()
