FROM --platform=$BUILDPLATFORM oven/bun:1.5.0@sha256:01967713f1169462f5d7a800801b3371a1061262bb44b9425a9049cee5d8eed8 AS bun

# Vite runs on Node, as in CI; under Bun's runtime it emits different code.
FROM --platform=$BUILDPLATFORM node:26.15.1-trixie-slim@sha256:a74d637856659a6f5bb7e8e815a0c9c0be1901711ae0d0279c1e8a53e8d0c27e AS web
COPY --from=bun /usr/local/bin/bun /usr/local/bin/bun
WORKDIR /app/web
RUN --mount=type=cache,target=/root/.bun/install/cache \
    --mount=type=bind,source=web/package.json,target=package.json \
    --mount=type=bind,source=web/bun.lock,target=bun.lock \
    bun install --frozen-lockfile
COPY web/ ./
RUN bun run build

FROM ghcr.io/astral-sh/uv:0.14.0@sha256:63f073253f2826c7776cfd6072c08003422c4ada0ed87c7edc734ad2358f2c7f AS uv

FROM python:3.15-slim@sha256:08a4c22c92b79ec821a7ad49768480039ee5b7accac3955228e75366e30abc8e AS build
COPY --from=uv /uv /bin/
ENV UV_COMPILE_BYTECODE=1 UV_LINK_MODE=copy UV_PYTHON_DOWNLOADS=0 UV_NO_DEV=1
WORKDIR /app
RUN --mount=type=cache,target=/root/.cache/uv \
    --mount=type=bind,source=pyproject.toml,target=pyproject.toml \
    --mount=type=bind,source=uv.lock,target=uv.lock \
    uv sync --frozen --no-install-project --no-editable
COPY pyproject.toml uv.lock README.md LICENSE NOTICE ./
COPY src/ src/
# The wheel packs the UI, so it must be in place before the project installs.
COPY --from=web /app/src/aims/ui/dist/ src/aims/ui/dist/
RUN --mount=type=cache,target=/root/.cache/uv \
    uv sync --locked --no-editable

FROM python:3.15-slim@sha256:08a4c22c92b79ec821a7ad49768480039ee5b7accac3955228e75366e30abc8e
RUN useradd --uid 10001 --user-group --create-home aims \
 && install -d -o aims -g aims /data /token
COPY --from=build /app/.venv /app/.venv
ENV PATH=/app/.venv/bin:$PATH XDG_DATA_HOME=/data PYTHONUNBUFFERED=1
USER aims
WORKDIR /home/aims
ENTRYPOINT ["aims"]
CMD ["--help"]
