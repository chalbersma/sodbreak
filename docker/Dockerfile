# syntax=docker/dockerfile:1
#
# The sodbreak images. Two run targets share one runtime base.
#
#   web      the dashboard and the read-only JSON API, under gunicorn
#   worker   the queue poller, which runs a cycle per claimed issue
#
# Build one with `docker build -f docker/Dockerfile --target web .`, or let the compose file
# build both. `compose.yaml` at the repository root is the supported way to run this.
#
# The builder installs in two steps on purpose. The first step depends on the lock file
# alone, so the harness dependency tree caches until a dependency changes. A one step
# install would rebuild that tree on every source edit.

# ---------------------------------------------------------------------------------------
# The Docker command line, for the worker target alone.
#
# `DockerContainer` starts the Act sandbox by running the `docker` executable. It does not
# talk to the socket itself. So the worker needs the client binary, and the web image must
# not carry it.
# ---------------------------------------------------------------------------------------
FROM docker:29-cli AS dockercli

# ---------------------------------------------------------------------------------------
# The builder. It holds uv and the build tools, and nothing it installs reaches the runtime
# image except the virtual environment.
# ---------------------------------------------------------------------------------------
FROM ghcr.io/astral-sh/uv:0.13-python3.14-trixie-slim AS builder

ENV UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy \
    UV_PYTHON_DOWNLOADS=never

WORKDIR /app

# Step one. The dependencies alone, keyed on the lock file.
RUN --mount=type=cache,target=/root/.cache/uv \
    --mount=type=bind,source=uv.lock,target=uv.lock \
    --mount=type=bind,source=pyproject.toml,target=pyproject.toml \
    uv sync --frozen --no-dev --no-install-project

# Step two. The project itself, which is fast.
#
# LICENSE is required, not decorative. `pyproject.toml` declares `license = { file =
# "LICENSE" }`, and hatchling raises `OSError: License file does not exist` without it.
COPY pyproject.toml uv.lock README.md LICENSE ./
COPY src/ ./src/
#
# `--no-editable` matters. uv installs the project as an editable pointer by default, and
# that pointer names /app/src. The runtime stage below copies the virtual environment and
# never copies the source, so an editable install produces a venv holding the console script
# and no package. The failure is `ModuleNotFoundError: No module named 'sodbreak'` at run
# time, from a build that reported success.
RUN --mount=type=cache,target=/root/.cache/uv \
    uv sync --frozen --no-dev --no-editable

# ---------------------------------------------------------------------------------------
# The runtime base. It carries no build tool and no uv.
#
# git is a runtime dependency, not a convenience. `sodbreak.forges.workspace` runs git from
# platform code to refresh a mirror, add a worktree, and push a branch. The plan puts the
# push outside the agent's shell on purpose, so the platform process needs the binary.
# ---------------------------------------------------------------------------------------
FROM python:3.14-slim-trixie AS runtime

RUN --mount=type=cache,target=/var/cache/apt,sharing=locked \
    --mount=type=cache,target=/var/lib/apt/lists,sharing=locked \
    apt-get update \
    && apt-get install -y --no-install-recommends git ca-certificates \
    && rm -rf /var/lib/apt/lists/*

ENV PATH="/app/.venv/bin:$PATH" \
    PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1

WORKDIR /app

COPY --from=builder /app/.venv /app/.venv
COPY config/ ./config/

# A fixed uid keeps a bind mounted file readable from the host.
RUN useradd --uid 10001 --create-home --shell /usr/sbin/nologin sodbreak \
    && mkdir -p /app/var \
    && chown -R sodbreak:sodbreak /app

# ---------------------------------------------------------------------------------------
# The web target. It serves the dashboard and the API.
#
# It runs as an unprivileged user, because nothing it does needs root. The health check uses
# the standard library, so the image needs no curl.
# ---------------------------------------------------------------------------------------
FROM runtime AS web

USER sodbreak
EXPOSE 8000

HEALTHCHECK --interval=10s --timeout=5s --start-period=20s --retries=5 \
    CMD ["python", "-c", "import urllib.request,sys;sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:8000/api/v1/health',timeout=4).status==200 else 1)"]

# gunicorn reads every value from the environment, because a worker process takes no command
# line argument of its own. See sodbreak.web.wsgi.
CMD ["gunicorn", "--bind", "0.0.0.0:8000", "--workers", "2", "--access-logfile", "-", \
     "sodbreak.web.wsgi:application"]

# ---------------------------------------------------------------------------------------
# The worker target. It polls the queue and runs a cycle per claimed issue.
#
# Two differences from the web target, and both come from the Act sandbox.
#
# 1. It carries the Docker command line, because `DockerContainer` runs that executable.
# 2. It runs as root. The mounted socket is root owned, and its group id differs per host,
#    so an unprivileged user cannot reach it without a host specific group. The socket
#    already grants control of the host daemon, so a non-root user would not contain this.
#    `compose.yaml` states the tradeoff, and running the worker on the host avoids it.
# ---------------------------------------------------------------------------------------
FROM runtime AS worker

COPY --from=dockercli /usr/local/bin/docker /usr/local/bin/docker

CMD ["sodbreak", "worker", "--text-logs"]
