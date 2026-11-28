# BookRS-Platform — embedding service, GPU build.
#
# The same service as embedding.Dockerfile with the CUDA build of
# PyTorch, for a machine with an NVIDIA GPU. Used only through
# compose.gpu.yaml; the default image stays CPU-only, because a library's
# server usually has no GPU and the CPU wheel is far smaller. The CUDA
# wheel adds roughly 2.5 GB of image layers.
#
# CUDA 12.6 wheels: they run on any NVIDIA driver from 560 on, newer
# drivers included (a driver supports every older CUDA runtime).
FROM python:3.13-slim

RUN useradd --create-home --uid 1000 bookrs

WORKDIR /app

COPY requirements-embed.txt .
RUN pip install --no-cache-dir --index-url https://download.pytorch.org/whl/cu126 torch \
 && pip install --no-cache-dir -r requirements-embed.txt

ENV HF_HOME=/app/.cache/huggingface
RUN mkdir -p /app/.cache/huggingface && chown -R bookrs /app/.cache

COPY bookrs/ ./bookrs/
COPY tests/ ./tests/
COPY pytest.ini .

USER bookrs
