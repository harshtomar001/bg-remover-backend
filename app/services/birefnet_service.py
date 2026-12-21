import gc
import logging
from pathlib import Path

import torch
from PIL import Image
from torchvision import transforms

from app.core.config import settings
from app.core.device import get_device_diagnostics, resolve_torch_device
from app.services.birefnet_arch import BiRefNet
from app.services.model_integrity import verify_model_artifacts

logger = logging.getLogger(__name__)

# --------------------------------------------------
# Configuration
# --------------------------------------------------

BASE_DIR = Path(__file__).resolve().parents[2]

MODEL_DIR = BASE_DIR / "models" / "BiRefNet-DIS5K"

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


class BiRefNetService:

    def __init__(self):
        self.model = None
        self.device = torch.device("cpu")

        self.preprocess = transforms.Compose([
            transforms.Resize(RESOLUTION),
            transforms.ToTensor(),
            transforms.Normalize(
                mean=[0.485, 0.456, 0.406],
                std=[0.229, 0.224, 0.225],
            ),
        ])

    def load_model(self):
        if self.model is not None:
            return

        if not MODEL_DIR.exists():
            raise FileNotFoundError(
                f"BiRefNet model directory not found: {MODEL_DIR}"
            )

        if settings.MODEL_INTEGRITY_CHECK_ENABLED:
            verify_model_artifacts("birefnet", MODEL_DIR.parent)

        self.device = resolve_torch_device()
        diagnostics = get_device_diagnostics(self.device)
        logger.info("Loading BiRefNet model", extra=diagnostics)

        self.model = BiRefNet.from_pretrained(
            str(MODEL_DIR),
            local_files_only=True,
            use_safetensors=True,
        )

        self.model.to(self.device)
        if self.device.type == "cpu" and _resolve_model_dtype(self.model) == torch.float16:
            self.model.float()
        self.model.eval()

        logger.info("BiRefNet model loaded successfully", extra=diagnostics)

    def unload_model(self) -> None:
        if self.model is not None:
            self.model = None
            gc.collect()
            if torch.cuda.is_available():
                torch.cuda.empty_cache()

    def predict(self, image: Image.Image) -> Image.Image:
        if self.model is None:
            raise RuntimeError(
                "BiRefNet model has not been loaded."
            )

        # Convert the image to RGB.
        image = image.convert("RGB")

        # Prepare the image for BiRefNet.
        input_tensor = self.preprocess(image).unsqueeze(0)

        model_dtype = _resolve_model_dtype(self.model)

        # Run model inference.
        with torch.inference_mode():
            predictions = self.model(input_tensor.to(self.device, dtype=model_dtype))

            mask = predictions[-1].sigmoid().float().cpu()

        # Extract the mask for our single input image.
        mask = mask[0].squeeze().float()

        # Convert the mask to a grayscale PIL image.
        mask_image = transforms.ToPILImage()(mask)

        # Resize the mask to the original image dimensions.
        mask_image = mask_image.resize(
            image.size,
            Image.Resampling.BILINEAR,
        )

        return mask_image

    def remove_background(self, image: Image.Image) -> Image.Image:
        """
        Remove the background and return a transparent RGBA image.
        """

        # Preserve the original image's RGB pixels.
        original_image = image.convert("RGB")

        # Predict the foreground mask.
        mask = self.predict(original_image)

        # Apply the mask as the alpha channel.
        result = original_image.copy()
        result.putalpha(mask)

        return result


# Shared storage instance.
birefnet_service = BiRefNetService()
