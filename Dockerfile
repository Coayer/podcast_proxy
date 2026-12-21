# 3.13 rather than a patch release, so each rebuild picks up the latest fixes
FROM python:3.13-slim AS builder
# Never download a Python: the venv must use the base image's interpreter, the
# only one present in the final stage. A downloaded one stays in the builder and
# leaves the venv's scripts pointing at nothing.
ENV UV_COMPILE_BYTECODE=1 UV_LINK_MODE=copy UV_PYTHON_DOWNLOADS=never
WORKDIR /app

COPY --from=ghcr.io/astral-sh/uv:latest /uv /usr/local/bin/uv

RUN --mount=type=cache,target=/root/.cache/uv \
    --mount=type=bind,source=uv.lock,target=uv.lock \
    --mount=type=bind,source=pyproject.toml,target=pyproject.toml \
    uv sync --locked --no-install-project --no-dev

COPY . /app
RUN --mount=type=cache,target=/root/.cache/uv \
    uv sync --locked --no-dev

FROM python:3.13-slim
WORKDIR /app

RUN apt-get update && apt-get install -y libmagic1 ffmpeg && rm -rf /var/lib/apt/lists/*

# This process fetches untrusted media and writes attacker-influenced filenames
# into the cache, so it must not run as root
RUN useradd --create-home --uid 10001 app

# yt-dlp needs a JS runtime (deno is enabled by default) to solve YouTube's
# signature/n challenges; without one, downloads fail with HTTP 403
COPY --from=denoland/deno:bin /deno /usr/local/bin/deno

COPY --from=builder --chown=app:app /app /app

# yt-dlp writes downloads here at runtime
RUN mkdir -p /app/cache && chown app:app /app/cache

USER app

# 8080 rather than 80: an unprivileged user cannot bind ports below 1024
EXPOSE 8080
ENV PATH="/app/.venv/bin:$PATH"
CMD ["gunicorn", "--workers", "2", "--threads", "4", "--worker-class", "gthread", "--bind", "0.0.0.0:8080", "wsgi"]
