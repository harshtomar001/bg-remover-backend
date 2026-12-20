# syntax=docker/dockerfile:1

FROM python:3.12.10-slim-bookworm

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    HOME=/home/appuser \
    STORAGE_ROOT=/app/storage \
    HF_HOME=/app/cache/huggingface \
    TORCH_HOME=/app/cache/torch

WORKDIR /app

# Install minimal OS runtime libraries required by OpenCV, Pillow, and PyTorch CPU.
RUN apt-get update && apt-get install -y --no-install-recommends \
    libgl1 \
    libglib2.0-0 \
    libgomp1 \
    libstdc++6 \
    && rm -rf /var/lib/apt/lists/*

# Create dedicated non-root application user and writable runtime directories.
RUN groupadd --gid 10001 appuser \
    && useradd --uid 10001 --gid appuser --create-home --home-dir /home/appuser --shell /usr/sbin/nologin appuser \
    && mkdir -p /app/storage /app/models /app/cache/huggingface /app/cache/torch /home/appuser/.transparent-background \
    && chown -R appuser:appuser /app /home/appuser

COPY requirements.txt ./

# Install pinned CPU-only PyTorch wheels first so PyPI CUDA wheels are not pulled
# into the default CPU runtime image, then install the remaining pinned dependencies.
RUN pip install --no-cache-dir --index-url https://download.pytorch.org/whl/cpu \
    torch==2.13.0 \
    torchvision==0.28.0 \
    && pip install --no-cache-dir -r requirements.txt

# Copy application source, Alembic migrations, and operational scripts.
COPY --chown=appuser:appuser app ./app
COPY --chown=appuser:appuser alembic ./alembic
COPY --chown=appuser:appuser alembic.ini ./
COPY --chown=appuser:appuser scripts ./scripts

USER appuser

EXPOSE 8000

HEALTHCHECK --interval=30s --timeout=5s --start-period=15s --retries=3 \
    CMD ["python", "-c", "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8000/health', timeout=3)"]

# Default role: FastAPI API server. Worker and Beat override this command in TASK-OPS-02.
CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000"]
