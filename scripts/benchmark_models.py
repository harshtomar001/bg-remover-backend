"""
Reproducible single-model benchmark utility for BGRemove AI.

Usage (from bg_remover_backend):
    .\\.venv-ai\\Scripts\\python.exe scripts\\benchmark_models.py --models inspyrenet --image mock_images\\test_input.png
"""
import argparse
import os
import time
from pathlib import Path

import psutil
import torch
from PIL import Image

from app.core.device import get_device_diagnostics, resolve_torch_device
from app.services.model_registry import model_manager


def benchmark_model(model_name: str, image_path: Path) -> dict[str, object]:
    process = psutil.Process(os.getpid())
    device = resolve_torch_device()
    diagnostics = get_device_diagnostics(device)

    if device.type == "cuda":
        torch.cuda.reset_peak_memory_stats(device)

    model = model_manager.get_model(model_name)

    load_start = time.perf_counter()
    model.load_model()
    load_seconds = time.perf_counter() - load_start

    with Image.open(image_path) as img:
        original = img.convert("RGB")
        width, height = original.size

    infer_start = time.perf_counter()
    result = model.remove_background(original)
    infer_seconds = time.perf_counter() - infer_start

    assert result.mode == "RGBA"
    assert result.size == (width, height)

    rss_mb = round(process.memory_info().rss / (1024 * 1024), 2)
    cuda_peak_mb = (
        round(torch.cuda.max_memory_allocated(device) / (1024 * 1024), 2)
        if device.type == "cuda"
        else None
    )

    model.unload_model()

    return {
        "model": model_name,
        "device": diagnostics["selected_device"],
        "pytorch_version": diagnostics["pytorch_version"],
        "input_dimensions": f"{width}x{height}",
        "load_time_s": round(load_seconds, 3),
        "inference_time_s": round(infer_seconds, 3),
        "process_rss_mb": rss_mb,
        "cuda_peak_mb": cuda_peak_mb,
    }


def main() -> None:
    parser = argparse.ArgumentParser(description="Benchmark BGRemove AI models sequentially.")
    parser.add_argument(
        "--models",
        nargs="+",
        default=["inspyrenet"],
        choices=["inspyrenet", "birefnet", "birefnet_hr"],
        help="Models to benchmark sequentially (unloaded between runs).",
    )
    parser.add_argument(
        "--image",
        type=Path,
        default=Path("mock_images/test_input.png"),
        help="Path to input image.",
    )
    args = parser.parse_args()

    if not args.image.exists():
        raise FileNotFoundError(f"Input image not found: {args.image}")

    for name in args.models:
        metrics = benchmark_model(name, args.image)
        print(metrics)


if __name__ == "__main__":
    main()
