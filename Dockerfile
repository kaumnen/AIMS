FROM --platform=$BUILDPLATFORM oven/bun:1.4.5@sha256:3aa040e5445efa09d75bb428a64ba50db13e2b3ac9b6b0c7f145615f62b2ee18 AS bun

# Vite runs on Node, as in CI; under Bun's runtime it emits different code.
FROM --platform=$BUILDPLATFORM node:26.13.1-trixie-slim@sha256:abe7e5a82b61a8ef67b315b85497c9e65173387ccf2f4a029248184b8e020be5 AS web
COPY --from=bun /usr/local/bin/bun /usr/local/bin/bun
WORKDIR /app/web
RUN --mount=type=cache,target=/root/.bun/install/cache \
    --mount=type=bind,source=web/package.json,target=package.json \
    --mount=type=bind,source=web/bun.lock,target=bun.lock \
    bun install --frozen-lockfile
COPY web/ ./
RUN bun run build

FROM ghcr.io/astral-sh/uv:0.13.10@sha256:a3ea1357342c1a4bf9a0c53a3deb1b55379aefa037338d8113d5771efa01774f AS uv

FROM python:3.15-slim@sha256:65a65fc7b30b06cb6df4930fd4650697cb23f4c2698ab81fc87e4b031bc36928 AS build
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

FROM python:3.15-slim@sha256:65a65fc7b30b06cb6df4930fd4650697cb23f4c2698ab81fc87e4b031bc36928
RUN useradd --uid 10001 --user-group --create-home aims \
 && install -d -o aims -g aims /data /token
COPY --from=build /app/.venv /app/.venv
ENV PATH=/app/.venv/bin:$PATH XDG_DATA_HOME=/data PYTHONUNBUFFERED=1
USER aims
WORKDIR /home/aims
ENTRYPOINT ["aims"]
CMD ["--help"]
