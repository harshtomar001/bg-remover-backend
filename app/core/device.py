from typing import Any

import torch

from app.core.config import settings

VALID_AI_DEVICES = {"auto", "cpu", "cuda"}


class DeviceConfigurationError(RuntimeError):
    """Raised when AI_DEVICE is invalid or CUDA is required but unavailable."""


def resolve_torch_device(device_setting: str | None = None) -> torch.device:
    """
    Resolve the PyTorch compute device from AI_DEVICE ('auto', 'cpu', 'cuda').

    - 'auto': selects 'cuda:0' when torch.cuda.is_available() is True, else 'cpu'.
    - 'cpu': always selects 'cpu'.
    - 'cuda': requires torch.cuda.is_available() == True, otherwise raises DeviceConfigurationError.
    """
    raw_value = device_setting if device_setting is not None else settings.AI_DEVICE
    mode = raw_value.strip().lower()

    if mode not in VALID_AI_DEVICES:
        raise DeviceConfigurationError(
            f"Invalid AI_DEVICE setting '{raw_value}'. Expected one of: auto, cpu, cuda."
        )

    if mode == "cpu":
        return torch.device("cpu")

    cuda_available = bool(torch.cuda.is_available())
    if mode == "cuda":
        if not cuda_available:
            raise DeviceConfigurationError(
                "AI_DEVICE is configured as 'cuda', but CUDA is not available in this PyTorch environment."
            )
        return torch.device("cuda:0")

    return torch.device("cuda:0" if cuda_available else "cpu")


def get_device_diagnostics(device: torch.device | None = None) -> dict[str, Any]:
    """Return non-sensitive PyTorch/CUDA runtime diagnostics for worker logging."""
    resolved = device if device is not None else resolve_torch_device()
    cuda_available = bool(torch.cuda.is_available())
    cuda_device_name: str | None = None
    if cuda_available:
        try:
            cuda_device_name = torch.cuda.get_device_name(0)
        except Exception:
            cuda_device_name = "unknown"

    return {
        "selected_device": str(resolved),
        "cuda_available": cuda_available,
        "cuda_device_name": cuda_device_name,
        "pytorch_version": torch.__version__,
    }
