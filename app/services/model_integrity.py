"""Model artifact integrity verification (FE-16D).

Verifies expected file sizes and SHA-256 digests for local model checkpoints
and configuration files before loading weights. Note: cryptographic hashes
verify artifact integrity against the recorded repository manifest; they do not
by themselves prove upstream source authenticity without external provenance.
"""

from __future__ import annotations

import hashlib
from dataclasses import dataclass
from pathlib import Path


class ModelIntegrityError(RuntimeError):
    """Raised when a model artifact is missing or fails integrity validation."""


@dataclass(frozen=True)
class ArtifactSpec:
    relative_path: str
    size_bytes: int
    sha256: str


MODEL_ARTIFACT_MANIFEST: dict[str, tuple[ArtifactSpec, ...]] = {
    "inspyrenet": (
        ArtifactSpec(
            relative_path="InSPyReNet/ckpt_base.pth",
            size_bytes=367520613,
            sha256="0a6fe2a73ab0532d6d0b8d82849a9760a226df719e3063d09b4149ece6f80fcd",
        ),
    ),
    "birefnet": (
        ArtifactSpec(
            relative_path="BiRefNet-DIS5K/config.json",
            size_bytes=411,
            sha256="4273891106aaf380f178281e0fdca01e9f09adcbc7f363e725ab244ab386f92d",
        ),
        ArtifactSpec(
            relative_path="BiRefNet-DIS5K/model.safetensors",
            size_bytes=884878856,
            sha256="6641691e0484f458e1f72ec15ecf2856c07de1bd9500a05895ba57f9b9da7bee",
        ),
    ),
    "birefnet_hr": (
        ArtifactSpec(
            relative_path="BiRefNet-HR/config.json",
            size_bytes=408,
            sha256="9afedeafb3250180fb7f74a7c7b179e192b20927feedcb10761f26568a86ce4a",
        ),
        ArtifactSpec(
            relative_path="BiRefNet-HR/model.safetensors",
            size_bytes=444473596,
            sha256="9d678bafec0b0019fbb073b7fd02f05ede25dc4b15254f23b2fb0be333200c0d",
        ),
    ),
}


def compute_sha256(path: Path, chunk_size: int = 1024 * 1024) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        while chunk := handle.read(chunk_size):
            digest.update(chunk)
    return digest.hexdigest()


def verify_artifact_spec(models_root: Path, spec: ArtifactSpec) -> None:
    artifact_path = models_root / spec.relative_path
    if artifact_path.is_symlink():
        raise ModelIntegrityError(f"Symlink model artifact is not permitted: {spec.relative_path}")

    resolved_root = models_root.resolve()
    resolved_artifact = artifact_path.resolve()
    if not resolved_artifact.is_relative_to(resolved_root):
        raise ModelIntegrityError(
            f"Model artifact escapes models root: {spec.relative_path}"
        )

    if not artifact_path.is_file():
        raise ModelIntegrityError(f"Required model artifact missing: {artifact_path}")

    actual_size = artifact_path.stat().st_size
    if actual_size != spec.size_bytes:
        raise ModelIntegrityError(
            f"Model artifact size mismatch for {spec.relative_path}: "
            f"expected {spec.size_bytes} bytes, got {actual_size} bytes."
        )

    actual_sha256 = compute_sha256(artifact_path)
    if actual_sha256.lower() != spec.sha256.lower():
        raise ModelIntegrityError(
            f"Model artifact SHA-256 mismatch for {spec.relative_path}."
        )


def verify_model_artifacts(model_key: str, models_root: Path) -> None:
    specs = MODEL_ARTIFACT_MANIFEST.get(model_key)
    if not specs:
        raise ModelIntegrityError(f"No integrity manifest registered for model '{model_key}'.")
    for spec in specs:
        verify_artifact_spec(models_root, spec)
