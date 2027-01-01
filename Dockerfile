# syntax=docker/dockerfile:1
FROM ghcr.io/astral-sh/uv:python3.12-bookworm-slim AS builder

ENV UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy

WORKDIR /app

COPY pyproject.toml uv.lock README.md ./
COPY src ./src

RUN uv sync --frozen --no-dev --no-editable

FROM python:3.12-slim-bookworm AS runtime

ENV PATH="/app/.venv/bin:$PATH" \
    PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1

WORKDIR /app

RUN apt-get update \
    && apt-get install -y --no-install-recommends pgbackrest postgresql-client \
    && rm -rf /var/lib/apt/lists/* \
    && groupadd --system duco \
    && useradd --system --gid duco --home-dir /app --shell /usr/sbin/nologin duco \
    && mkdir -p /app/config /data /backups \
    && chown -R duco:duco /app /data /backups

COPY --from=builder --chown=duco:duco /app/.venv /app/.venv
COPY --from=builder --chown=duco:duco /app/src /app/src
COPY --chown=duco:duco pyproject.toml README.md alembic.ini ./
COPY --chown=duco:duco migrations ./migrations

USER duco

EXPOSE 2806-2815

CMD ["python", "-m", "duco_server.main"]
