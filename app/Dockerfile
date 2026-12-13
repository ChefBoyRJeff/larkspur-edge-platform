# syntax=docker/dockerfile:1
# Larkspur Track image. Built in CI for linux/amd64 and linux/arm64 (see .github/workflows/image.yml).

FROM ghcr.io/astral-sh/uv:0.13.13 AS uv

# --- build stage: resolve and install locked dependencies into /app/.venv ---
FROM python:3.15-slim-trixie AS build
COPY --from=uv /uv /usr/local/bin/uv
ENV UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy \
    UV_PYTHON_DOWNLOADS=never \
    UV_PROJECT_ENVIRONMENT=/app/.venv
WORKDIR /src
# Dependencies first, so this layer is reused until uv.lock changes.
COPY pyproject.toml uv.lock ./
RUN --mount=type=cache,target=/root/.cache/uv \
    uv sync --locked --no-dev --no-install-project
COPY src ./src
RUN --mount=type=cache,target=/root/.cache/uv \
    uv sync --locked --no-dev --no-editable
# Fail the build if the templates did not make it into the installed package. The glob keeps the
# check independent of the Python version; it must match exactly one installed copy.
RUN set -- /app/.venv/lib/python3.*/site-packages/larkspur_track/templates/base.html \
    && test "$#" -eq 1 && test -f "$1"

# --- runtime stage: no uv, no build tools, non-root ---
FROM python:3.15-slim-trixie AS runtime
# Debian security fixes published after the python image was built. CI passes its run ID as
# APT_REFRESH, so this layer is rebuilt on every run instead of reused from an older cache.
ARG APT_REFRESH=local
RUN echo "security updates: ${APT_REFRESH}" \
    && apt-get update \
    && apt-get upgrade -y --no-install-recommends \
    && rm -rf /var/lib/apt/lists/*
RUN groupadd --system --gid 10001 larkspur \
    && useradd --system --uid 10001 --gid 10001 --no-create-home --shell /usr/sbin/nologin larkspur
# The base image ships pip, which carries its own copies of urllib3, msgpack and setuptools.
# The app never uses pip at runtime (uv installed everything in the build stage), so remove it.
RUN python -m pip uninstall --yes pip
WORKDIR /app
COPY --from=build /app/.venv /app/.venv
# Migrations run from this image as a Kubernetes job before each release.
COPY alembic.ini ./
COPY migrations ./migrations
ENV PATH="/app/.venv/bin:${PATH}" \
    PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1
USER 10001:10001
EXPOSE 8000
# Proxy headers are trusted because only Traefik can reach the pod (NetworkPolicy).
CMD ["uvicorn", "larkspur_track.main:app", "--host", "0.0.0.0", "--port", "8000", \
     "--proxy-headers", "--forwarded-allow-ips", "*"]
