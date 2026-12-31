# syntax=docker/dockerfile:1
#
# The sodbreak images. Three run targets share one tool base.
#
#   web       the dashboard and the read-only JSON API, under gunicorn
#   worker    the queue poller, which runs a cycle per claimed issue
#   sandbox   the throwaway container the Act stage starts, once per run
#
# Build one with `docker build -f docker/Dockerfile --target web .`, or let the compose file
# build them. `compose.yaml` at the repository root is the supported way to run this.
#
# ## mise owns every tool version
#
# `mise.toml` at the repository root pins python, uv, and gitleaks. The `tools` stage below
# runs `mise install` against that file, and every other stage builds on `tools`. So a local
# developer and a container resolve the identical version of each, and a bump is one edit in
# one file. `mise.sandbox.toml` extends it for the sandbox target alone, the way
# `mise.docs.toml` extends it for the diagram renderers.
#
# Two tools cannot come from mise. git has no registry entry, and make has only a conda
# backend and an asdf source build. Both arrive through apt in the `tools` stage, and the
# version then follows the Debian release in the FROM line.
#
# ## Why the builder installs in two steps
#
# The first step depends on the lock file alone, so the harness dependency tree caches until a
# dependency changes. A one step install would rebuild that tree on every source edit.

# ---------------------------------------------------------------------------------------
# The mise binary. This image holds one static file and no shell, so it exists to be copied
# out rather than to run.
#
# The tag here is the one place the mise version lives, because mise is the installer and not
# one of the tools it installs. `mise.toml` carries a matching `min_version`, and
# tests/test_compose.py asserts the two agree.
# ---------------------------------------------------------------------------------------
FROM ghcr.io/jdx/mise:2026.12.2 AS mise

# ---------------------------------------------------------------------------------------
# The Docker command line, for the worker target alone.
#
# `DockerContainer` starts the Act sandbox by running the `docker` executable. It does not
# talk to the socket itself. So the worker needs the client binary, and no other image does.
# ---------------------------------------------------------------------------------------
FROM docker:29-cli AS dockercli

# ---------------------------------------------------------------------------------------
# The tool base. Every other stage starts here.
#
# It carries the tools and no application code. The application arrives in `runtime` below,
# and the sandbox never receives any, because the sandbox runs somebody else's repository.
# ---------------------------------------------------------------------------------------
FROM debian:trixie-slim AS tools

# What mise does not package.
#
# git is a runtime dependency rather than a convenience. `sodbreak.forges.workspace` runs git
# from platform code to refresh a mirror, add a worktree, and push a branch. The plan puts the
# push outside the agent's shell on purpose, so the platform process needs the binary.
#
# make reaches the sandbox alone in practice, because `act.allowed_commands` names it. It costs
# little, and splitting the apt layer per target would cost a second base image.
#
# ca-certificates lets mise verify a download, and lets every later stage reach an HTTPS API.
#
# fonts-dejavu-core is what draws the Gantt chart. merman measures text with a real font when
# it writes a PNG, and it discovers a system font by default. A slim Debian image holds no
# font at all, so merman exits 3 with "selected font sources contain no usable font faces"
# and the weekly Jira comment posts with no chart. The package weighs about 1.5 MB and needs
# no flag in `sodbreak.mermaid.render`, because the default discovery reads /usr/share/fonts.
RUN --mount=type=cache,target=/var/cache/apt,sharing=locked \
    --mount=type=cache,target=/var/lib/apt/lists,sharing=locked \
    apt-get update \
    && apt-get install -y --no-install-recommends \
        git openssh-client make ca-certificates fonts-dejavu-core \
    && rm -rf /var/lib/apt/lists/*

# `/opt/bin` holds a symlink per installed executable, and `mise/shims` stays off PATH.
#
# A shim is the normal way to use mise, and it is the wrong way here. A shim resolves its
# version from the config file it finds by walking up from the current directory. Two of these
# images run somewhere else: `compose.yaml` gives the worker `working_dir: ${PWD}`, and the
# sandbox runs in `/work`, which holds somebody else's repository. The shim then reports `no
# version is set for shim: python` and exits 1, from an image where `mise install` succeeded.
#
# A symlink to the real binary carries no lookup, so it works from any directory. mise still
# owns the version. It owns it at build time rather than at run time.
#
# MISE_TRUSTED_CONFIG_PATHS replaces `mise trust`. A build has no terminal to confirm at, and
# an untrusted config makes mise read no tool at all.
ENV MISE_DATA_DIR=/mise \
    MISE_CACHE_DIR=/mise/cache \
    MISE_TRUSTED_CONFIG_PATHS=/app \
    MISE_YES=1 \
    PATH="/opt/bin:$PATH" \
    PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1

WORKDIR /app

# `mise.lock` is why this image and your laptop agree on a patch version. The pins in
# `mise.toml` are loose, so `mise install` with no lock file resolves `python = "3.14"` to
# whatever patch is newest on the day of the build. Copy the lock file and the build gets the
# version your last `make tools-lock` recorded.
#
# The symlink to the interpreter install directory is separate from `/opt/bin`, because uv
# reads `UV_PYTHON` and wants the interpreter rather than a directory of names. Every stage
# below derives from this one, so the symlink and its target exist in all of them. That is what
# lets `runtime` copy a virtual environment that `builder` created.
# The mise binary arrives as a bind mount rather than a COPY. It weighs 174 MB, it is needed
# only while this one command runs, and a COPY would add that weight to every image below. A
# bind mount leaves no layer. `mise.toml` and `mise.lock` stay in the image, so a person inside
# a container can still read which versions it holds.
COPY mise.toml mise.lock ./
RUN --mount=type=bind,from=mise,source=/usr/local/bin/mise,target=/usr/local/bin/mise \
    --mount=type=cache,target=/mise/cache,sharing=locked \
    mise install \
    && mkdir -p /opt/bin \
    && for dir in $(mise bin-paths); do ln -sf "$dir"/* /opt/bin/; done \
    && ln -s "$(mise where python)" /opt/python

ENV UV_PYTHON=/opt/python/bin/python3

# ---------------------------------------------------------------------------------------
# The builder. It resolves the dependency tree, and nothing it writes reaches a run target
# except the virtual environment.
# ---------------------------------------------------------------------------------------
FROM tools AS builder

# `never` is the point rather than a speed choice. uv would otherwise download its own
# interpreter when it disliked the one on PATH, and the image would then hold a python that
# mise.toml does not name.
ENV UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy \
    UV_PYTHON_DOWNLOADS=never

# Step one. The dependencies alone, keyed on the lock file.
#
# `--extra cluster` pulls the Kubernetes client the dispatcher creates Jobs with, and the
# harness's Kubernetes sandbox beside it. Both images get it, because the builder is shared
# and a worker image that lacked it would fail at the first `sodbreak dispatch` with a
# message naming an install step nobody can run inside a pod.
RUN --mount=type=cache,target=/root/.cache/uv \
    --mount=type=bind,source=uv.lock,target=uv.lock \
    --mount=type=bind,source=pyproject.toml,target=pyproject.toml \
    uv sync --frozen --no-dev --no-install-project --extra cluster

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
    uv sync --frozen --no-dev --no-editable --extra cluster

# ---------------------------------------------------------------------------------------
# The application base. It carries the virtual environment and the shipped configuration.
# ---------------------------------------------------------------------------------------
FROM tools AS runtime

ENV PATH="/app/.venv/bin:$PATH"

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
#
# `--preload` is not a speed option here. It is what makes the forms work. Without it each
# worker imports the module itself, so each one generates its own Flask secret key when
# SODBREAK_WEB_SECRET_KEY is unset. Worker A then signs a session cookie that worker B cannot
# read, flask-wtf reports `The CSRF session token is missing`, and every button answers 400
# about half the time. With `--preload` the master builds the application once and forks, so
# every worker shares one key. Set SODBREAK_WEB_SECRET_KEY to keep a session across a restart
# as well, because a restart still generates a new key.
#
# The storage clients stay safe across the fork, because both stores build their boto3 client
# in a cached property on first use rather than at import time. So each worker opens its own
# connection after the fork rather than sharing one from the master.
CMD ["gunicorn", "--bind", "0.0.0.0:8000", "--workers", "2", "--preload", \
     "--access-logfile", "-", "sodbreak.web.wsgi:application"]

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

# ---------------------------------------------------------------------------------------
# The Act sandbox. The worker starts one container from this image per Act run, and removes
# it afterward. Nothing in `compose.yaml` runs it as a service.
#
# ## Why this is its own image
#
# Every name in `act.allowed_commands` has to resolve here. The default used to be
# `python:3.14-slim-trixie`, which provided one of the six. The agent then wrote a correct
# change, failed to run `pytest`, `ruff`, and `git diff --check`, and reported the plan step
# as failed. The pull request was real and the stage said FAILED.
#
# The image also carries the linters, because the Act stage checks its own work through a
# `make` target. A program make starts is a child process rather than a tool call, so the
# harness gate never reads its name and the allowlist cannot supply it. Only this image can.
#
# It is not the worker image for two reasons. The worker image puts `/app/.venv/bin` first on
# PATH, so `uv run pytest` inside another repository could resolve sodbreak's own pytest
# against that repository's code. And the container is the boundary the harness documentation
# asks for, so an image holding the platform's code is the wrong thing to hand an agent that
# reads Jira text.
#
# ## It runs as root, on purpose
#
# The worker mounts the worktree with `--volume <root>:/work`, and that tree belongs to
# whichever user the worker runs as. A second uid inside the sandbox could not write the files
# it was started to change. Root here contains nothing extra: the agent already owns the whole
# container, and the container is the boundary.
# ---------------------------------------------------------------------------------------
FROM tools AS sandbox

# `.mise/locks/` is required, not scratch state. Two linters come from the pypi backend,
# because neither has a plain registry entry. That backend resolves a dependency tree rather
# than one release asset, so `mise lock` writes a uv lock file per tool under
# `.mise/locks/mise.sandbox/`. mise then refuses to install without it and says `dependency
# sidecar ... No such file or directory`. So the directory is committed and copied, the same
# way mise.sandbox.lock is. Regenerate both with `make tools-lock`.
COPY mise.sandbox.toml mise.sandbox.lock ./
COPY .mise/ ./.mise/
# MISE_ENV loads mise.toml and mise.sandbox.toml together, so python and uv stay on the
# version the platform runs and ripgrep and the linters arrive on top. The symlink loop repeats
# the one in `tools`, because each new tool needs a name in /opt/bin too.
RUN --mount=type=bind,from=mise,source=/usr/local/bin/mise,target=/usr/local/bin/mise \
    --mount=type=cache,target=/mise/cache,sharing=locked \
    MISE_ENV=sandbox mise install \
    && for dir in $(MISE_ENV=sandbox mise bin-paths); do ln -sf "$dir"/* /opt/bin/; done

# git refuses to read a repository owned by another uid, and it reports `detected dubious
# ownership`. The mounted worktree belongs to the host user whenever the worker runs on the
# host rather than in a container. The agent runs `git diff --check` and `git status`, so the
# refusal would cost it a plan step.
#
# The scope is as wide as it looks, and that is correct here. This image mounts exactly one
# tree, it holds no repository of its own, and it is thrown away after each run.
RUN git config --system --add safe.directory '*'

# The target repository picks its own interpreter, which is the one difference from the other
# stages. A repository pinned to 3.12 would otherwise fail every `uv run`, and that repository
# is not sodbreak. So uv may fetch one here and nowhere else.
#
# `UV_PYTHON` has to be cleared rather than left inherited. The value from `tools` names the
# interpreter mise.toml pins, and uv reads it as an override that beats the target repository's
# own `.python-version`.
ENV UV_PYTHON= \
    UV_PYTHON_DOWNLOADS=automatic \
    UV_LINK_MODE=copy

WORKDIR /work

# This stage declares no CMD on purpose. `DockerContainer` passes its own keepalive command,
# `while :; do sleep 86400; done`, so a CMD here would never run. The loop needs /bin/sh, which
# the Debian base carries.
