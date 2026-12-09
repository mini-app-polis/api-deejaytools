# The API's image. The canonical pipeline's build stage builds and tests it
# from here, and Railway builds the same commit from here when the pipeline
# deploys it (.railway/railway.ts), so the base image,
# interpreter patch and system packages are recorded in the repo instead of
# inferred by a builder at build time (CD-021).
#
# Base images are pinned by digest (CD-022) — the same python and uv digests
# as db-ops. To move to a newer patch, look up the tag's current digest and
# replace it here, in a commit of its own.
#
# The start command is the image's CMD, and only here: .railway/railway.ts,
# which declares the rest of the service's settings, deliberately does not
# repeat it (CD-017 accepts either, not both). It is wrapped in /bin/sh -c
# for the `&&` and $PORT.
#
# uvicorn reads its worker count from WEB_CONCURRENCY, which defaults here to
# 2: the event load test peaked under one vCPU, and every worker is a process
# that holds its own memory, which Railway bills by the minute. Change it with
# that setting, and resize the pool in database.py with it
# (docs/OPERATIONS.md, "Workers and database connections").
#
# MALLOC_ARENA_MAX caps glibc's per-thread malloc arenas. Song uploads are
# assembled, tagged and sent in worker threads (asyncio.to_thread), and each
# arena keeps the buffers freed into it.
#
# MALLOC_MMAP_THRESHOLD_ fixes the size from which glibc gives a buffer its
# own mapping, returned to the system when it is freed, at 128 KiB. Left to
# glibc, the threshold rises to the largest buffer freed so far (up to
# 32 MiB), so song chunks, assembled songs and Drive transfers land in the
# arenas, and a worker holds its busiest moment's memory until it restarts
# (docs/OPERATIONS.md, "Memory").
#
# FFmpeg measures uploaded songs for the audio checks (docs/OPERATIONS.md,
# "FFmpeg"): ffprobe reads the format, and ffmpeg's ebur128 filter with
# peak=true measures loudness and true peak. It is Debian's package for the
# release the pinned base image is built on, so moving the base digest is
# what moves it; the build fails if the binaries or the filter are missing.
#
# SOURCE_COMMIT is the commit the image is built from, which GET /version
# reports: the build stage passes it as a build argument, and the deploy
# stage sets it on the Railway service, which passes a service variable to
# the ARG of its name. Empty outside a pipeline build.

FROM python:3.14-slim-bookworm@sha256:3fe1a0b6c2d6b2ebb572906cdabeca75aeb558c0c17db5ffefbcf8094871c32b

COPY --from=ghcr.io/astral-sh/uv:0.13.5@sha256:32a7bb39b496babbd997b0a39a4d66c126bdaf5661b302bf6f06abda8deca6ff /uv /usr/local/bin/uv

RUN apt-get update \
    && apt-get install --yes --no-install-recommends ffmpeg \
    && rm -rf /var/lib/apt/lists/* \
    && command -v ffprobe \
    && ffmpeg -hide_banner -version | head -n 1 \
    && ffmpeg -hide_banner -filters | grep -qw ebur128

WORKDIR /app
ENV UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy \
    UV_PROJECT_ENVIRONMENT=/app/.venv \
    PYTHONUNBUFFERED=1 \
    WEB_CONCURRENCY=2 \
    MALLOC_ARENA_MAX=2 \
    MALLOC_MMAP_THRESHOLD_=131072 \
    PATH="/app/.venv/bin:${PATH}"

# Dependencies first, so a code-only change reuses this layer. The version
# file is copied early because hatchling reads the version from it.
COPY pyproject.toml uv.lock ./
COPY src/api_deejaytools/_version.py src/api_deejaytools/_version.py
RUN uv sync --locked --no-dev --no-install-project
COPY src ./src
COPY scripts ./scripts
COPY migrations ./migrations
RUN uv sync --locked --no-dev

# After the layers above, so a new commit reuses them.
ARG SOURCE_COMMIT=""
ENV SOURCE_COMMIT=${SOURCE_COMMIT}

# CD-023: the final stage runs unprivileged. Song upload chunks are written under /tmp/dj-upload-chunks, which an
# unprivileged user can create.
RUN useradd --system --uid 10001 --no-create-home --home-dir /app app
USER app

CMD ["/bin/sh", "-c", "python scripts/apply_migrations.py && python scripts/backfill_principals.py && exec uvicorn src.api_deejaytools.main:app --host 0.0.0.0 --port ${PORT:-3001}"]