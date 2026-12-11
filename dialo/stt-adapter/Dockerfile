# Dialo hosted-STT adapter (DEMO ONLY: with a hosted provider, audio leaves this machine).
# Build context is this folder:   docker build -t dialo/stt-adapter:local .
#
# No secrets are baked in: the provider key and the adapter token arrive as environment variables at run time.
# The image holds no audio and writes nothing to disk; run it with a read-only root filesystem.

ARG PYTHON_IMAGE=python:3.12-slim-bookworm

FROM ${PYTHON_IMAGE} AS build
COPY --from=ghcr.io/astral-sh/uv:0.12.17 /uv /bin/uv
ENV UV_COMPILE_BYTECODE=1 UV_LINK_MODE=copy UV_PYTHON_DOWNLOADS=never UV_PROJECT_ENVIRONMENT=/app/.venv
WORKDIR /app
# Dependencies first (cached until the lock file changes), then the adapter itself.
COPY pyproject.toml uv.lock ./
RUN uv sync --frozen --no-dev --no-install-project
COPY src ./src
RUN uv sync --frozen --no-dev

FROM ${PYTHON_IMAGE}
LABEL org.opencontainers.image.title="dialo-stt-adapter" \
      org.opencontainers.image.description="Hosted speech-to-text adapter. DEMO ONLY: audio leaves this machine." \
      org.opencontainers.image.licenses="Apache-2.0"
RUN groupadd --system --gid 10001 stt \
 && useradd --system --uid 10001 --gid stt --home-dir /app --no-create-home stt
COPY --from=build --chown=stt:stt /app /app
ENV PATH=/app/.venv/bin:$PATH \
    PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    STT_HOST=0.0.0.0 \
    STT_PORT=8000
USER stt
WORKDIR /app
EXPOSE 8000
HEALTHCHECK --interval=30s --timeout=5s --start-period=10s --retries=3 \
  CMD ["python", "-c", "import os, urllib.request; urllib.request.urlopen('http://127.0.0.1:' + os.environ.get('STT_PORT', '8000') + '/health', timeout=4)"]
CMD ["python", "-m", "stt_adapter"]
