FROM ghcr.io/astral-sh/uv:python3.14-trixie-slim AS builder

ENV UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy \
    UV_PYTHON_DOWNLOADS=0 \
    UV_NO_DEV=1

WORKDIR /app

RUN --mount=type=cache,target=/root/.cache/uv \
    --mount=type=bind,source=uv.lock,target=uv.lock \
    --mount=type=bind,source=pyproject.toml,target=pyproject.toml \
    uv sync --locked --no-install-project

COPY pyproject.toml uv.lock main.py ./
COPY templates ./templates
COPY static ./static

RUN --mount=type=cache,target=/root/.cache/uv \
    uv sync --locked


# ---------- runtime: same Python, without uv ----------
FROM python:3.14-slim-trixie

RUN groupadd --system wichtel \
 && useradd --system --gid wichtel --no-create-home wichtel \
 && mkdir /data \
 && chown wichtel:wichtel /data

COPY --from=builder --chown=wichtel:wichtel /app /app

ENV PATH="/app/.venv/bin:$PATH" \
    PYTHONUNBUFFERED=1 \
    WICHTEL_DB=/data/wichtel.db

WORKDIR /app
USER wichtel
VOLUME /data
EXPOSE 8000

# trust X-Forwarded-* headers so invitation links get the right scheme and host
# when running behind a reverse proxy
CMD ["fastapi", "run", "main.py", "--port", "8000", "--proxy-headers", "--forwarded-allow-ips", "*"]
