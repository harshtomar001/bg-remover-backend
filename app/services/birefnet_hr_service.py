import gc
import logging
from pathlib import Path

import torch
from PIL import Image
from torchvision import transforms
from torchvision.transforms import InterpolationMode
from transformers import AutoModelForImageSegmentation

from app.core.device import get_device_diagnostics, resolve_torch_device

logger = logging.getLogger(__name__)

# Configuration

BASE_DIR = Path(__file__).resolve().parents[2]

MODEL_DIR = BASE_DIR / "models" / "BiRefNet-HR"

RESOLUTION = (1024, 1024)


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

        self.device = resolve_torch_device()
        diagnostics = get_device_diagnostics(self.device)
        logger.info("Loading BiRefNet-HR model", extra=diagnostics)

        self.model = AutoModelForImageSegmentation.from_pretrained(
            str(MODEL_DIR),
            trust_remote_code=True,
            local_files_only=True,
            use_safetensors=True,
        )

        self.model.to(self.device)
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

        with torch.inference_mode():
            predictions = self.model(input_tensor.to(self.device))

            mask = predictions[-1].sigmoid().cpu()

        mask = mask[0].squeeze().float()

        mask_image = transforms.ToPILImage()(mask)

        mask_image = mask_image.resize(
            image.size,
            Image.Resampling.BILINEAR
        )

        return mask_image


# Shared storage instance

birefnet_hr_service = BiRefNetHRService()
