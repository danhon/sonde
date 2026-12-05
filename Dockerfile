# syntax=docker/dockerfile:1.7

# Build/venv stage, on the runtime's own base with a pinned uv copied in:
# Astral stopped updating uv:python3.12-bookworm-slim on 2026-02-04, so a
# rebuild never got Debian's fixes (reverse-proxy python-apps.md). uv pinned
# by version, a release at least 3 days old (IMG-2).
FROM python:3.12-slim AS builder
COPY --from=ghcr.io/astral-sh/uv:0.13.6 /uv /uvx /bin/
ENV UV_PYTHON_DOWNLOADS=never

WORKDIR /app

# Dependency metadata first so the dep layer caches independently of source.
# An empty README.md: hatchling needs the file, because pyproject declares a
# readme field, and the real one would re-run this layer on every README edit
# (PY-1).
COPY pyproject.toml uv.lock ./
RUN touch README.md

# Two-step sync, both --frozen, so uv.lock is authoritative for the dependency
# tree AND for the project install. `uv pip install .` would work here but goes
# through the pip-compat shim and resolves outside the lock, which is exactly
# the guarantee --frozen exists to give. uv sync creates /app/.venv itself, so
# no separate `uv venv` step is needed.
ENV UV_PROJECT_ENVIRONMENT=/app/.venv
RUN uv sync --frozen --no-dev --no-install-project

COPY sonde/ ./sonde/
RUN uv sync --frozen --no-dev


# Runtime stage: the builder's base, so the .venv's python is the same one.
FROM python:3.12-slim
# Debian's security fixes, ahead of the base image's next publish: on
# 2026-11-22 python:3.12-slim (published 2026-11-05) still had zlib
# 1.3.1-1+b1, open to CVE-2026-85091 (reverse-proxy python-apps.md).
RUN apt-get update && apt-get upgrade -y --no-install-recommends \
    && rm -rf /var/lib/apt/lists/*

RUN useradd -m -u 10001 appuser

WORKDIR /app

COPY --from=builder --chown=appuser:appuser /app/.venv /app/.venv
COPY --from=builder --chown=appuser:appuser /app/sonde /app/sonde
COPY --from=builder --chown=appuser:appuser /app/pyproject.toml /app/pyproject.toml

# The runtime stage carries the venv but not uv, so the console script is
# invoked directly rather than via `uv run`. In a container that is also the
# better call: the environment is already resolved and frozen at build time, so
# re-checking it on every start buys nothing. `uv run` remains correct for local
# development, where the environment can drift.
ENV PATH="/app/.venv/bin:${PATH}"

# Defaults — override in .env or compose.yml
ENV DB_PATH="/data/sonde.db" \
    BACKUP_DIR="/backup" \
    WEB_HOST="0.0.0.0" \
    WEB_PORT="8090"

RUN mkdir -p /data /backup /logs && chown -R appuser:appuser /data /backup /logs

EXPOSE 8090

USER appuser

# Declared last so per-deploy changes don't bust the layers above.
ARG GIT_SHA=dev
ARG BUILD_TIME=
ENV BUILD_SHA="${GIT_SHA}" \
    BUILD_TIME="${BUILD_TIME}"

CMD ["sonde", "--schedule"]
