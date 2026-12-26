# One entrypoint, one image per role. `test` is for the container tests and is never published.
# Base images are pinned by the digest of their multi-arch index.

# ghcr.io/astral-sh/uv:0.12.17
FROM ghcr.io/astral-sh/uv:0.12.17@sha256:10787c682e4184e4f290de1171fd4703dc63de99221f10fe1c99002ce7fa9acc AS uv

# python:3.14-slim (3.14.11-slim-trixie)
FROM python:3.14-slim@sha256:6d1ef73b35eb9aa9e2e268517bc82e2e8ec7a74dbac397b46c70b020331084d0 AS python

# The base image ships no bytecode, and a read-only root cannot cache it at run time.
FROM python AS runtime
ENV PYTHONDONTWRITEBYTECODE=1 \
    PATH=/opt/venv/bin:/usr/local/bin:/usr/local/sbin:/usr/sbin:/usr/bin:/sbin:/bin
# A new named volume copies the owner and mode of the directory it is mounted on. The parent stays
# traversable, so that another UID given with --user can use a directory that it owns below it.
RUN python -m compileall -q /usr/local/lib/python3.14 \
    && install -d -m 0755 /data \
    && install -d -m 0700 -o 10001 -g 10001 \
        /data/private /data/index /data/downloads /data/bot /run/tg-folder
USER 10001:10001

# pyaes has no wheel and is built from its sdist here; it is pure Python, so no compiler is needed.
FROM python AS builder
COPY --from=uv /uv /usr/local/bin/uv
ENV UV_PROJECT_ENVIRONMENT=/opt/venv \
    UV_PYTHON_DOWNLOADS=never \
    UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy
WORKDIR /build
COPY pyproject.toml uv.lock README.md LICENSE .python-version ./

FROM builder AS build-reader
RUN --mount=type=cache,target=/root/.cache/uv \
    uv sync --locked --no-dev --no-editable --no-install-project
COPY tg_folder ./tg_folder
RUN --mount=type=cache,target=/root/.cache/uv \
    uv sync --locked --no-dev --no-editable

FROM builder AS build-telegram
RUN --mount=type=cache,target=/root/.cache/uv \
    uv sync --locked --no-dev --no-editable --no-install-project --extra telegram
COPY tg_folder ./tg_folder
RUN --mount=type=cache,target=/root/.cache/uv \
    uv sync --locked --no-dev --no-editable --extra telegram

FROM builder AS build-bot
RUN --mount=type=cache,target=/root/.cache/uv \
    uv sync --locked --no-dev --no-editable --no-install-project --extra bot
COPY tg_folder ./tg_folder
RUN --mount=type=cache,target=/root/.cache/uv \
    uv sync --locked --no-dev --no-editable --extra bot

FROM builder AS build-test
RUN --mount=type=cache,target=/root/.cache/uv \
    uv sync --locked --no-dev --no-editable --no-install-project --extra telegram --extra bot
COPY tg_folder ./tg_folder
RUN --mount=type=cache,target=/root/.cache/uv \
    uv sync --locked --no-dev --no-editable --extra telegram --extra bot

FROM runtime AS telegram
COPY --from=build-telegram /opt/venv /opt/venv
ENTRYPOINT ["tg-folder"]

FROM runtime AS bot
COPY --from=build-bot /opt/venv /opt/venv
ENTRYPOINT ["tg-folder"]

# The real CLI with the synthetic Telegram from tests/support. Set TGF_FAKE_WORLD to use it.
FROM runtime AS test
COPY --from=build-test /opt/venv /opt/venv
COPY tests/__init__.py /opt/tg-test/tests/
COPY tests/support /opt/tg-test/tests/support
COPY fixtures/folder.json /opt/tg-test/fixtures/
ENV PYTHONPATH=/opt/tg-test
ENTRYPOINT ["python", "-m", "tests.support.fake_main"]

# Last, so that a build without --target yields the smallest image.
FROM runtime AS reader
COPY --from=build-reader /opt/venv /opt/venv
ENTRYPOINT ["tg-folder"]
