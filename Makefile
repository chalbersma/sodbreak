# Thin wrappers around uv, mise, and pre-commit. Every target here is one command a human or
# a CI job runs. The logic lives in the tools, not in this file.
#
# Run `make` with no target for the list.

.DEFAULT_GOAL := help
SHELL := /bin/bash
.SHELLFLAGS := -eu -o pipefail -c

UV ?= uv
# Every Python path ruff checks. The pre-commit hook checks every tracked Python file, so
# this list has to cover the same ground. A shorter list lets `make lint` pass while the
# commit hook fails, which wastes a commit.
PYTHON_SRC := src tests scripts docs/conf.py docs/_tools
COV_MIN ?= 85

.PHONY: help
help: ## Show this list
	@grep -hE '^[a-zA-Z0-9_-]+:.*?## ' $(MAKEFILE_LIST) \
		| awk 'BEGIN {FS = ":.*?## "}; {printf "  \033[36m%-16s\033[0m %s\n", $$1, $$2}'

# ---------------------------------------------------------------------------------------
# Setup
# ---------------------------------------------------------------------------------------

.PHONY: tools
tools: ## Install the OS tools from mise.toml (python, uv, gitleaks, merman)
	mise install

.PHONY: tools-docs
tools-docs: ## Install the diagram renderers from mise.docs.toml (java, plantuml)
	MISE_ENV=docs mise install

.PHONY: tools-deploy
tools-deploy: ## Install the cluster tools from mise.deploy.toml (helm, kubectl, k3d)
	MISE_ENV=deploy mise install

.PHONY: tools-sandbox
tools-sandbox: ## Install the Act sandbox tools from mise.sandbox.toml (ripgrep, linters)
	MISE_ENV=sandbox mise install

.PHONY: tools-lock
tools-lock: ## Record the exact version of every tool in mise.lock and its siblings
	# The pins in mise.toml are loose. `python = "3.14"` resolves to whatever patch is newest
	# on the day somebody runs `mise install`, so a container built today and a laptop set up
	# last month differ by a patch. The lock file closes that, and docker/Dockerfile copies it
	# into the image. Run this after you change a version, and commit the result.
	mise install
	MISE_ENV=sandbox mise install
	MISE_ENV=docs mise install
	MISE_ENV=deploy mise install

.PHONY: vendor-htmx
vendor-htmx: ## Fetch the pinned htmx build into the static directory and verify its digest
	# web-assets.toml names the version and the digest. The file it writes is committed, so a
	# fresh clone needs no network and the pages serve htmx from their own origin. Run this
	# after you change the version in web-assets.toml, and commit what it writes.
	$(UV) run python scripts/vendor_assets.py htmx

.PHONY: vendor-check
vendor-check: ## Report whether every committed browser asset matches its pin
	$(UV) run python scripts/vendor_assets.py htmx --check

.PHONY: install
install: ## Create the virtual environment and install every dependency group
	$(UV) sync --all-groups

.PHONY: hooks
hooks: ## Install the git pre-commit hooks
	$(UV) run pre-commit install

.PHONY: setup
setup: tools install hooks ## Do everything a fresh clone needs

# ---------------------------------------------------------------------------------------
# Quality
# ---------------------------------------------------------------------------------------

.PHONY: lint
lint: ## Check style and formatting without changing a file
	$(UV) run ruff check $(PYTHON_SRC)
	$(UV) run ruff format --check $(PYTHON_SRC)

.PHONY: format
format: ## Fix what ruff can fix, then format
	$(UV) run ruff check --fix $(PYTHON_SRC)
	$(UV) run ruff format $(PYTHON_SRC)

.PHONY: test
test: ## Run the test suite with coverage. Needs no network, no container, and no cluster.
	$(UV) run pytest --cov=sodbreak --cov-report=term-missing --cov-fail-under=$(COV_MIN)

.PHONY: test-fast
test-fast: ## Run the test suite with no coverage report
	$(UV) run pytest -q

.PHONY: secrets
secrets: ## Scan the git history and the working tree for secrets
	# Two passes, because neither one covers the other. `git` reads the commit history and
	# sees no uncommitted file. `dir` reads the files on disk, including an untracked one,
	# which `pre-commit run --all-files` skips.
	#
	# Each pass reads its own config, and the two differ by one allowlist. `.gitleaks.dir.toml`
	# extends `.gitleaks.toml` and exempts `.envrc`, which holds the real credentials. Without
	# that split this target exits 1 on every clean tree. The pre-commit hook keeps reading the
	# base file, so `git add -f .envrc` still fails. See the header of `.gitleaks.dir.toml`.
	gitleaks git --config .gitleaks.toml --redact --verbose
	gitleaks dir --config .gitleaks.dir.toml --redact --verbose

.PHONY: precommit
precommit: ## Run every pre-commit hook against every file
	$(UV) run pre-commit run --all-files

.PHONY: check
check: lint test secrets ## Everything CI runs

# ---------------------------------------------------------------------------------------
# Running it locally
# ---------------------------------------------------------------------------------------

.PHONY: dev
dev: ## Serve the dashboard and the API against an in-memory store on port 8000
	# The memory backend needs no container and no cluster, so the store starts empty and
	# it empties again on exit. Every page renders, because a page with nothing to show is
	# what a fresh install looks like. Point SODBREAK_STORAGE_BACKEND at dynamo to read a
	# real store instead.
	#
	# This target sets no session key, so the process generates one and logs a warning. The
	# `sodbreak-env-assignment` gitleaks rule blocks a SODBREAK_ secret value in a tracked
	# file, and this file is tracked. A generated key changes on every reload, so a form the
	# browser opened before a code change reports itself stale. Reload the page and retry.
	# Export SODBREAK_WEB_SECRET_KEY from .envrc to hold one key across a restart.
	SODBREAK_STORAGE_BACKEND=memory \
		$(UV) run sodbreak serve --debug

.PHONY: dev-check
dev-check: ## Build the web application, print every route as JSON, and exit
	SODBREAK_STORAGE_BACKEND=memory $(UV) run sodbreak serve --check

# ---------------------------------------------------------------------------------------
# The local stack
#
# `make dev` above needs no container and holds nothing between runs. These targets run the
# real stores instead, so a cycle survives a restart. See docs/running-locally.md.
#
# compose.yaml reads PWD from the environment, which make passes through. The worker needs
# it to mount one path that both the worker and the host daemon read the same way.
# ---------------------------------------------------------------------------------------

COMPOSE ?= docker compose

# The physical path, with every symlink resolved. bash sets PWD to the path you typed, so a
# `cd` through a symlink leaves a logical path in it. Both paths name one directory on the
# host, and the difference still breaks the worker, because the symlink does not exist inside
# the container.
#
# git is what turns the difference into a failure. A worktree records an absolute path in two
# files, so `git worktree add` under a logical path writes a `gitdir:` nothing in the container
# can resolve. The next cycle then reports `not a git repository` and refuses the worktree it
# wrote itself. `git worktree repair` rewrites those pointers, and resolving the path here
# stops the need for it.
export PWD := $(shell pwd -P)

# The Act sandbox image. The worker starts a container from this per Act run, through the host
# daemon, so the image has to exist on the host rather than inside the worker.
SANDBOX_IMAGE ?= sodbreak-sandbox:local

.PHONY: sandbox-build
sandbox-build: ## Build the Act sandbox image the worker starts for each Act run
	# `act.container_image` names this image. Every name in `act.allowed_commands` has to
	# resolve inside it. A stock python image provides python alone, and the agent then writes
	# a correct change, fails to run the tests, and reports the plan step as failed.
	#
	# This is not a compose service. Nothing runs it as a long lived container. The worker
	# starts one from it per Act run and removes it afterward.
	$(COMPOSE) --profile sandbox build sandbox

.PHONY: stack-up
stack-up: sandbox-build ## Build the images and start the local stack on port 8000
	$(COMPOSE) up -d --build
	@echo
	@echo "  dashboard      http://127.0.0.1:8000"
	@echo "  api            http://127.0.0.1:8000/api/v1/openapi.json"
	@echo "  blob browser   http://127.0.0.1:8888"
	@echo
	@echo "  follow the logs with: make stack-logs"

.PHONY: stack-down
stack-down: ## Stop the local stack and keep the stored records
	$(COMPOSE) down

.PHONY: stack-reset
stack-reset: ## Stop the local stack and discard every stored record
	$(COMPOSE) down --volumes

.PHONY: stack-logs
stack-logs: ## Follow the logs from every service
	$(COMPOSE) logs --follow

.PHONY: stack-ps
stack-ps: ## Show what the local stack is running
	$(COMPOSE) ps

.PHONY: stack-config
stack-config: ## Resolve compose.yaml and print it. It prints your real tokens.
	# Every ${VAR} resolves here, so a token direnv exported appears in this output. Read it
	# at your terminal. Never paste it into an issue, a chat, or a log.
	$(COMPOSE) config

# ---------------------------------------------------------------------------------------
# Models
#
# Three sources supply a model name. A flag beats a variable, and a variable beats every
# file. So reading config/sodbreak.toml does not tell you what a run uses. These two targets
# ask the process instead. See docs/configuration.md.
# ---------------------------------------------------------------------------------------

# Which compose service `make stack-models` reads. `worker` is the one that carries a model
# credential.
MODEL_SERVICE ?= worker

.PHONY: list-set-models
list-set-models: ## Show every role, the model it reaches, and whether that model can start
	# This reads your own shell, which direnv fills from .envrc. A key you never exported
	# reads as unset here. Run `make stack-models` to read the container instead.
	#
	# Nothing below prints a credential. Each line names the variable and its state only.
	@echo
	@echo "== Configuration files, in the order the loader reads them ======================"
	@echo
	@$(UV) run sodbreak config paths
	@echo
	@echo "== Every role, its model, the backend behind it, and whether it can start ======="
	@echo
	@$(UV) run sodbreak llm roles
	@echo
	@echo "   Change a role in the [models] table in config/sodbreak.toml."
	@echo "   Override one role for one run with SODBREAK_MODELS__<role>, such as"
	@echo "   SODBREAK_MODELS__actor=test. A role name holding a dot needs env(1), because"
	@echo "   bash refuses to export a variable name with a dot in it."
	@echo "   Read every backend sodbreak ships, with its variable, through: sodbreak llm list"
	@echo
	@echo "== Whether each backend a role names can start =================================="
	@echo
	@echo "   A FAIL line names the variable to export. This target then exits non-zero."
	@echo
	@$(UV) run sodbreak llm check

.PHONY: stack-models
stack-models: ## Read the role table inside the worker container, to compare with the host
	# The container resolves its own values. compose.yaml forwards a named list of variables
	# rather than the whole environment, so the host and the container can disagree. `web`
	# receives no model credential and `worker` receives every one, so this reads `worker`.
	#
	# `run` starts a throwaway container, so the worker does not have to be up. It builds the
	# image first when no image exists yet.
	$(COMPOSE) run --rm --no-deps $(MODEL_SERVICE) sodbreak llm roles

# ---------------------------------------------------------------------------------------
# Documentation
# ---------------------------------------------------------------------------------------

.PHONY: apidoc
apidoc: ## Regenerate the autodoc stub pages under docs/api
	$(UV) run sphinx-apidoc --force --separate --module-first --no-toc \
		--output-dir docs/api src/sodbreak

.PHONY: docs
docs: ## Build the Sphinx site. A warning fails the build.
	MISE_ENV=docs $(UV) run sphinx-build -W --keep-going -b html docs docs/_build/html

.PHONY: docs-serve
docs-serve: docs ## Build the site and serve it on port 8080
	$(UV) run python -m http.server 8080 --directory docs/_build/html

.PHONY: docs-clean
docs-clean: ## Remove the built site and the generated diagrams
	rm -rf docs/_build

# ---------------------------------------------------------------------------------------
# Housekeeping
# ---------------------------------------------------------------------------------------

.PHONY: clean
clean: docs-clean ## Remove build output and caches
	rm -rf .pytest_cache .ruff_cache .coverage htmlcov dist
	find . -name __pycache__ -type d -prune -exec rm -rf {} +
