# syntax=docker/dockerfile:1

FROM ghcr.io/astral-sh/uv:0.5-python3.12-bookworm-slim AS builder
WORKDIR /app

COPY pyproject.toml uv.lock README.md ./
RUN uv sync --frozen --no-dev --extra gemini --no-install-project

COPY proto ./proto
COPY src ./src
RUN uv sync --frozen --no-dev --extra gemini

FROM python:3.12-slim-bookworm AS runtime
WORKDIR /app

RUN apt-get update && apt-get install -y --no-install-recommends \
    supervisor \
    curl \
    && rm -rf /var/lib/apt/lists/*

ARG GIT_SHA=dev
ENV RSS_DISTILL_GIT_SHA=${GIT_SHA} \
    RSS_DISTILL_CONFIG=/app/config/config.yaml \
    RSS_DISTILL__SERVER__HOST=0.0.0.0 \
    RSS_DISTILL__SERVER__PORT=8080 \
    RSS_DISTILL__SERVER__DB_PATH=/app/data/rss_distill.db \
    RSS_DISTILL__SERVICES__HOST=127.0.0.1 \
    RSS_DISTILL__SERVICES__LOG_DIR=/app/logs \
    PATH="/app/.venv/bin:${PATH}" \
    PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1

RUN groupadd -r appuser && useradd -r -g appuser -d /app appuser \
    && mkdir -p /app/config /app/data /app/logs /app/docker \
    && chown -R appuser:appuser /app

COPY --from=builder --chown=appuser:appuser /app/.venv /app/.venv
COPY --from=builder --chown=appuser:appuser /app/src /app/src
COPY --chown=appuser:appuser config/config.example.yaml /app/config/config.example.yaml
COPY --chown=appuser:appuser docker/supervisord.conf /app/docker/supervisord.conf

EXPOSE 8080

HEALTHCHECK --interval=30s --timeout=5s --start-period=15s --retries=3 \
    CMD curl -fsS http://127.0.0.1:8080/healthz || exit 1

USER appuser
CMD ["supervisord", "-n", "-c", "/app/docker/supervisord.conf"]
