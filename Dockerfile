# Multi-stage build for Medusa Backend

# Stage 1: Builder
FROM python:3.14-slim AS builder

COPY --from=ghcr.io/astral-sh/uv:latest /uv /bin/uv

WORKDIR /app

ENV UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy

RUN apt-get update && apt-get install -y --no-install-recommends \
    build-essential \
    && rm -rf /var/lib/apt/lists/*

COPY pyproject.toml uv.lock ./

RUN --mount=type=cache,target=/root/.cache/uv \
    uv sync --locked --no-install-project --no-dev


# Stage 2: Runner
FROM python:3.14-slim AS runner

ARG APP_VERSION
ARG APP_COMMIT
ARG APP_BRANCH
ARG APP_BUILD_NUMBER

ENV APP_VERSION=${APP_VERSION} \
    APP_COMMIT=${APP_COMMIT} \
    APP_BRANCH=${APP_BRANCH} \
    APP_BUILD_NUMBER=${APP_BUILD_NUMBER} \
    PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PORT=8080 \
    PATH="/app/.venv/bin:$PATH"

LABEL maintainer="shizamuru-dev" \
      org.opencontainers.image.title="Medusa Backend" \
      org.opencontainers.image.description="BSU Schedule API"

WORKDIR /app

RUN groupadd --gid 1001 app && \
    useradd --uid 1001 --gid app --shell /usr/sbin/nologin --no-create-home app

RUN mkdir -p /app/data /app/logs && \
    chown -R app:app /app

COPY --from=builder /app/.venv /app/.venv

COPY --chown=app:app . .

COPY --chown=app:app docker-entrypoint.sh /usr/local/bin/docker-entrypoint.sh

RUN chmod +x /usr/local/bin/docker-entrypoint.sh

USER app

EXPOSE ${PORT}

HEALTHCHECK --interval=30s --timeout=10s --start-period=20s --retries=3 \
    CMD python -c "import os, urllib.request, sys; sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:' + os.environ['PORT'] + '/docs', timeout=5).getcode() == 200 else 1)"

ENTRYPOINT ["/usr/local/bin/docker-entrypoint.sh"]