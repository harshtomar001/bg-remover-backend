import gc
import logging
from pathlib import Path

import torch
from PIL import Image
from transparent_background import Remover

from app.core.config import settings
from app.core.device import get_device_diagnostics, resolve_torch_device
from app.services.model_integrity import verify_model_artifacts

logger = logging.getLogger(__name__)

BASE_DIR = Path(__file__).resolve().parents[2]

MODEL_CHECKPOINT = (
    BASE_DIR / "models" / "InSPyReNet" / "ckpt_base.pth"
)


class InSPyReNetService:

    def __init__(self):
        self.model = None
        self.device = "cpu"

    def load_model(self) -> None:
        if self.model is not None:
            return

        if not MODEL_CHECKPOINT.exists():
            raise FileNotFoundError(
                f"InSPyReNet checkpoint not found: {MODEL_CHECKPOINT}"
            )

        if settings.MODEL_INTEGRITY_CHECK_ENABLED:
            verify_model_artifacts("inspyrenet", MODEL_CHECKPOINT.parents[1])

        resolved_device = resolve_torch_device()
        self.device = "cuda:0" if resolved_device.type == "cuda" else "cpu"
        diagnostics = get_device_diagnostics(resolved_device)
        logger.info("Loading InSPyReNet model", extra=diagnostics)

        self.model = Remover(
            mode="base",
            device=self.device,
            ckpt=str(MODEL_CHECKPOINT),
        )

    def unload_model(self) -> None:
        if self.model is not None:
            self.model = None
            gc.collect()
            if torch.cuda.is_available():
                torch.cuda.empty_cache()

    def predict_mask(self, image: Image.Image) -> Image.Image:
        if self.model is None:
            raise RuntimeError(
                "InSPyReNet model has not been loaded."
            )

        original = image.convert("RGB")

        with torch.inference_mode():
            pred_map = self.model.process(
                original,
                type="map",
            )

        mask = pred_map.convert("L")

        if mask.size != original.size:
            mask = mask.resize(
                original.size,
                Image.Resampling.BILINEAR,
            )

        return mask


# Shared storage instance
inspyrenet_service = InSPyReNetService()
