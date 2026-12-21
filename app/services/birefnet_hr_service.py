import gc
import logging
from pathlib import Path

import torch
from PIL import Image
from torchvision import transforms
from torchvision.transforms import InterpolationMode

from app.core.config import settings
from app.core.device import get_device_diagnostics, resolve_torch_device
from app.services.birefnet_arch import BiRefNet
from app.services.model_integrity import verify_model_artifacts

logger = logging.getLogger(__name__)

# Configuration

BASE_DIR = Path(__file__).resolve().parents[2]

MODEL_DIR = BASE_DIR / "models" / "BiRefNet-HR"

RESOLUTION = (1024, 1024)


def _resolve_model_dtype(model: object) -> torch.dtype:
    params_fn = getattr(model, "parameters", None)
    if callable(params_fn):
        try:
            first_param = next(iter(params_fn()), None)
        except TypeError:
            first_param = None
        if first_param is not None and isinstance(getattr(first_param, "dtype", None), torch.dtype):
            return first_param.dtype
    return torch.float32


class BiRefNetHRService:

    def __init__(self):
        self.model = None
        self.device = torch.device("cpu")

        self.preprocess = transforms.Compose([
            transforms.Resize(
                RESOLUTION,
                interpolation=InterpolationMode.BILINEAR
            ),
            transforms.ToTensor(),
            transforms.Normalize(
                mean=[0.485, 0.456, 0.406],
                std=[0.229, 0.224, 0.225]
            ),
        ])

    def load_model(self):
        if self.model is not None:
            return

        if not MODEL_DIR.exists():
            raise FileNotFoundError(
                f"BiRefNet-HR model directory not found: {MODEL_DIR}"
            )

        if settings.MODEL_INTEGRITY_CHECK_ENABLED:
            verify_model_artifacts("birefnet_hr", MODEL_DIR.parent)

        self.device = resolve_torch_device()
        diagnostics = get_device_diagnostics(self.device)
        logger.info("Loading BiRefNet-HR model", extra=diagnostics)

        self.model = BiRefNet.from_pretrained(
            str(MODEL_DIR),
            local_files_only=True,
            use_safetensors=True,
        )

        self.model.to(self.device)
        if self.device.type == "cpu" and _resolve_model_dtype(self.model) == torch.float16:
            # PyTorch CPU kernels do not support float16 weights; keep float16 on CUDA.
            self.model.float()
        self.model.eval()

        logger.info("BiRefNet-HR model loaded successfully", extra=diagnostics)

    def unload_model(self) -> None:
        if self.model is not None:
            self.model = None
            gc.collect()
            if torch.cuda.is_available():
                torch.cuda.empty_cache()

    def predict_mask(self, image: Image.Image) -> Image.Image:
        if self.model is None:
            raise RuntimeError(
                "BiRefNet-HR model has not been loaded."
            )

        image = image.convert("RGB")

        input_tensor = self.preprocess(image).unsqueeze(0)

        model_dtype = _resolve_model_dtype(self.model)

        with torch.inference_mode():
            predictions = self.model(input_tensor.to(self.device, dtype=model_dtype))

            mask = predictions[-1].sigmoid().float().cpu()

        mask = mask[0].squeeze().float()

        mask_image = transforms.ToPILImage()(mask)

        mask_image = mask_image.resize(
            image.size,
            Image.Resampling.BILINEAR
        )

        return mask_image


# Shared storage instance

birefnet_hr_service = BiRefNetHRService()
