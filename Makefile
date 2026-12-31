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
		| awk 'BEGIN {FS = ":.*?## "}; {printf "  \033[36m%-20s\033[0m %s\n", $$1, $$2}'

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
	#
	# The dev user signs every request in as a platform admin, with no identity provider.
	# It refuses to coexist with SODBREAK_AUTH_ISSUER, so a shell that exports a real issuer
	# has to unset it to use this target.
	SODBREAK_STORAGE_BACKEND=memory \
	SODBREAK_AUTH_DEV_USER=dev@example.invalid \
		$(UV) run sodbreak serve --debug

.PHONY: dev-check
dev-check: ## Build the web application, print every route as JSON, and exit
	SODBREAK_STORAGE_BACKEND=memory $(UV) run sodbreak serve --check

# ---------------------------------------------------------------------------------------
# The local stack, on compose
#
# `make dev` above needs no container and holds nothing between runs. These targets run the
# real stores instead, so a cycle survives a restart. See docs/running-locally.md.
#
# ## Why every target here says `legacy-`
#
# The Helm chart under deploy/helm/sodbreak is the deployment path, and `make deploy-local`
# below runs the same five processes in a cluster. Two definitions of one stack drift, so
# compose.yaml goes away in a later branch. The prefix says that at the command line rather
# than in a comment nobody reads. Nothing here is broken, and nothing here is where new work
# belongs.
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

# This target carries no `legacy-` prefix, and that is deliberate. The chart needs this image
# too. The worker reaches the host daemon through a mounted socket under compose and under the
# chart alike, so the image has to exist on that daemon either way. Only the build definition
# lives in compose.yaml, which is one definition rather than two.
#
# Three other places quote the name `make sandbox-build` to a person who hit a missing image:
# src/sodbreak/act/sandbox.py, the `act.container_image` description in src/sodbreak/config.py,
# and tests/test_act_sandbox.py asserts on it. Renaming it breaks that message.
.PHONY: sandbox-build
sandbox-build: ## Build the Act sandbox image the worker starts for each Act run
	# `act.container_image` names this image. Every name in `act.allowed_commands` has to
	# resolve inside it. A stock python image provides python alone, and the agent then writes
	# a correct change, fails to run the tests, and reports the plan step as failed.
	#
	# This is not a compose service. Nothing runs it as a long lived container. The worker
	# starts one from it per Act run and removes it afterward.
	$(COMPOSE) --profile sandbox build sandbox

.PHONY: legacy-stack-up
legacy-stack-up: sandbox-build ## Build the images and start the compose stack on port 8000
	$(COMPOSE) up -d --build
	@echo
	@echo "  dashboard      http://127.0.0.1:8000"
	@echo "  api            http://127.0.0.1:8000/api/v1/openapi.json"
	@echo "  blob browser   http://127.0.0.1:8888"
	@echo
	@echo "  follow the logs with: make legacy-stack-logs"

.PHONY: legacy-stack-down
legacy-stack-down: ## Stop the compose stack and keep the stored records
	$(COMPOSE) down

.PHONY: legacy-stack-reset
legacy-stack-reset: ## Stop the compose stack and discard every stored record
	$(COMPOSE) down --volumes

.PHONY: legacy-stack-logs
legacy-stack-logs: ## Follow the logs from every compose service
	$(COMPOSE) logs --follow

.PHONY: legacy-stack-ps
legacy-stack-ps: ## Show what the compose stack is running
	$(COMPOSE) ps

.PHONY: legacy-stack-config
legacy-stack-config: ## Resolve compose.yaml and print it. It prints your real tokens.
	# Every ${VAR} resolves here, so a token direnv exported appears in this output. Read it
	# at your terminal. Never paste it into an issue, a chat, or a log.
	$(COMPOSE) config

# ---------------------------------------------------------------------------------------
# The cluster
#
# The same five processes, in Kubernetes, from deploy/helm/sodbreak. This is the deployment
# path. See docs/deploying.md.
#
# Every target here needs `make tools-deploy` first, which installs helm, kubectl, and k3d
# from mise.deploy.toml.
#
# ## Why cluster-up forwards two host paths into the node
#
# A k3d node is itself a container, and it runs containerd rather than Docker. So there is no
# docker socket on the node and no checkout on it either. `--volume` forwards both from the
# host, and the worker pod then hostPath mounts them off the node. The daemon the worker
# reaches is therefore the one on your laptop, which is the same daemon `make sandbox-build`
# built the image into.
#
# The checkout path repeats itself on both sides for the reason compose.yaml gives: the Act
# sandbox mount is `--volume <root>:/work` resolved by that daemon, and git records an
# absolute path in a worktree, so a mismatch reports `not a git repository` rather than an
# empty directory.
# ---------------------------------------------------------------------------------------

CHART        := deploy/helm/sodbreak
RELEASE      ?= sodbreak
FORWARD_PORT ?= 8000
NAMESPACE    ?= sodbreak
CLUSTER      ?= sodbreak
KUBE_CONTEXT ?= k3d-$(CLUSTER)
WEB_IMAGE    ?= sodbreak:local
WORKER_IMAGE ?= sodbreak-worker:local

# Every tool below comes from mise.deploy.toml, and that file is an MISE_ENV config rather than
# the default one. So a bare `k3d` on your PATH resolves to nothing, and a bare `helm` resolves
# to whatever version a machine happens to carry. The second one is the quiet failure: the chart
# renders under Helm 4.3.1 exactly as it does under the pinned 4.3.3, and 4.3.1 is missing
# security fixes. Running each command through `mise exec` picks the pinned version instead.
MISE_DEPLOY  := MISE_ENV=deploy mise exec --
HELM         := $(MISE_DEPLOY) helm
K3D          := $(MISE_DEPLOY) k3d
KUBECTL      := $(MISE_DEPLOY) kubectl --context $(KUBE_CONTEXT) --namespace $(NAMESPACE)

.PHONY: cluster-up
cluster-up: ## Create the local k3d cluster the chart installs into
	$(K3D) cluster create $(CLUSTER) \
		--volume /var/run/docker.sock:/var/run/docker.sock \
		--volume $(PWD)/var:$(PWD)/var \
		--wait
	@echo
	@echo "  next: make image-load && make deploy-local"

.PHONY: cluster-down
cluster-down: ## Delete the local k3d cluster and everything in it
	$(K3D) cluster delete $(CLUSTER)

.PHONY: image-load
image-load: sandbox-build ## Build the images and import them into the k3d cluster
	# `sandbox-build` first, and not for the cluster. The worker starts the Act sandbox through
	# the host daemon, so that image has to exist there rather than in the node.
	$(COMPOSE) build web worker
	$(K3D) image import $(WEB_IMAGE) $(WORKER_IMAGE) --cluster $(CLUSTER)

.PHONY: helm-lint
helm-lint: ## Lint the chart and render every values file
	$(HELM) lint $(CHART)
	@for values in $(CHART)/values-*.yaml; do \
		echo "== helm template --values $$values"; \
		$(HELM) template $(RELEASE) $(CHART) --values "$$values" >/dev/null; \
	done
	@echo "== helm template with the chart defaults"
	@$(HELM) template $(RELEASE) $(CHART) >/dev/null

# Forward one variable from the shell to helm, by name.
#
# Each one reads the value make imported from the environment, and emits nothing at all when
# that variable is unset. So a name direnv did not export is absent from the release rather
# than present and empty, which is the rule templates/configmap.yaml keeps on the other side.
#
# The placeholder below is lowercase on purpose. tests/test_chart.py reads every real call out
# of this file by name, so an uppercase one in a comment reads as a name to forward.
#
# The `$$` is a literal dollar sign in the recipe. make writes `--set-string ...="$NAME"` and
# the shell expands it, so the value passes from the environment to helm without make ever
# holding it in an expansion a `make -n` would print.
#
# ## Why the name is an argument rather than written out
#
# Spelling each pair out puts the name of a credential, an equals sign, and a dollar sign into
# a tracked file, one line per name. `sodbreak-env-assignment` and `sodbreak-provider-key` in
# .gitleaks.toml both read that as a named credential assigned a value, because the value class
# accepts any run of non space characters and a shell expansion is one. Eight findings, every
# one of them the name of a variable rather than anybody's secret.
#
# Neither rule may be loosened to fix that. The forwarding pattern is what keeps credentials
# out of this file, so a scan that fails on it is a scan a person learns to skip. Passing the
# name as an argument removes the `NAME=` text instead, and the detector stays strict.
define forward-secret
$(if $($(1)),--set-string secrets.values.$(1)="$$$(1)")
endef

# The same, for a value that is not a secret and belongs in the ConfigMap.
define forward-config
$(if $($(1)),--set-string config.$(1)="$$$(1)")
endef

# The four PWD values only make knows. values-local.yaml explains why the worker Deployment
# needs the host checkout's var/ at the same path inside the pod. They belong to deployment
# mode alone: a Job in cronjob mode has an emptyDir at /app/var and no host path at all, so
# deploy-local-cronjob empties this variable and the chart defaults (var/mirrors and
# var/worktrees, relative to /app) apply. Leaving them in place sent a Job to a laptop path
# that does not exist in its pod, and the run failed before it could clone anything.
LOCAL_PATHS ?= \
	--set-string worker.hostPaths[0].path="$(PWD)/var" \
	--set-string worker.hostPaths[0].mountPath="$(PWD)/var" \
	--set-string config.SODBREAK_FORGE_MIRROR_ROOT="$(PWD)/var/mirrors" \
	--set-string config.SODBREAK_FORGE_WORKTREE_ROOT="$(PWD)/var/worktrees"

.PHONY: deploy-local
deploy-local: ## Install or upgrade the release in the local cluster
	# Every credential comes from the shell direnv loaded, through --set-string, so no value
	# below reaches a tracked file. A name your shell does not set is simply absent, and
	# templates/configmap.yaml skips an empty value for the same reason compose.yaml uses the
	# bare `NAME:` form. The two `forward-` functions above carry one name each.
	#
	# The four PWD values are the ones only make knows. values-local.yaml explains them.
	#
	# `worker.workingDir` is deliberately not one of them, even though compose.yaml sets
	# `working_dir: ${PWD}` on the same service. Compose can only do that because it also mounts
	# the host config directory at the matching path. A cluster has no host checkout to mount,
	# so moving the worker out of /app would leave it reading no configuration file at all.
	#
	# The `@` matters. make echoes a recipe line before it runs, and this one carries every
	# token in plain text. Without it a terminal, a CI log, and a screen share all get the
	# values, which is the same mistake `legacy-stack-config` makes on purpose and this target
	# has no reason to repeat.
	@$(HELM) upgrade --install $(RELEASE) $(CHART) \
		--kube-context $(KUBE_CONTEXT) --namespace $(NAMESPACE) --create-namespace \
		--values $(CHART)/values-local.yaml $(EXTRA_VALUES) --wait --timeout 10m \
		$(LOCAL_PATHS) \
		$(call forward-secret,SODBREAK_WEB_SECRET_KEY) \
		$(call forward-secret,SODBREAK_API_TOKEN_KEY) \
		$(call forward-secret,SODBREAK_SECRETS_KEY) \
		$(call forward-secret,SODBREAK_OIDC_CLIENT_SECRET) \
		$(call forward-config,SODBREAK_AUTH_ISSUER) \
		$(call forward-config,SODBREAK_AUTH_CLIENT_ID) \
		$(call forward-config,SODBREAK_AUTH_ADMINS) \
		$(call forward-config,SODBREAK_JIRA_URL) \
		$(call forward-config,SODBREAK_JIRA_PROJECT_KEY) \
		$(call forward-config,SODBREAK_JIRA_EPIC) \
		$(call forward-config,SODBREAK_JIRA_FRAMEWORK_TYPE) \
		$(call forward-config,SODBREAK_JIRA_AUTO_FILE_FRAMEWORK) \
		$(call forward-config,SODBREAK_JIRA_MAX_FRAMEWORK_ISSUES) \
		$(call forward-config,SODBREAK_JIRA_REFILE_AFTER_DAYS) \
		$(call forward-secret,SODBREAK_JIRA_USER) \
		$(call forward-secret,SODBREAK_JIRA_TOKEN) \
		$(call forward-config,SODBREAK_FORGE_KIND) \
		$(call forward-config,SODBREAK_FORGE_ORG) \
		$(call forward-config,SODBREAK_FORGE_REPO) \
		$(call forward-config,SODBREAK_FORGE_BASE_URL) \
		$(call forward-config,SODBREAK_FORGE_REPO_URL) \
		$(call forward-secret,SODBREAK_GITHUB_TOKEN) \
		$(call forward-secret,SODBREAK_BITBUCKET_TOKEN) \
		$(call forward-secret,ANTHROPIC_API_KEY) \
		$(call forward-secret,FIREWORKS_API_KEY) \
		$(call forward-config,FIREWORKS_BASE_URL) \
		$(call forward-secret,OLLAMA_API_KEY) \
		$(call forward-config,OLLAMA_BASE_URL) \
		$(call forward-secret,LITELLM_API_KEY) \
		$(call forward-config,LITELLM_API_BASE) \
		$(call forward-secret,AWS_BEARER_TOKEN_BEDROCK) \
		$(call forward-config,SODBREAK_PROVIDERS__BEDROCK__CREDENTIALS)
	# The upgrade alone does not roll a pod after `make image-load`. The tag stays
	# `:local` and the pull policy is `Never`, so the pod spec is identical and Kubernetes
	# has nothing to replace. The checksum annotations roll a pod when the ConfigMap or the
	# Secret changed, and a rebuilt image changes neither. Without this line a developer
	# rebuilds, deploys, reads `Upgrade complete`, and then tests the old code.
	#
	# Only the web deployment restarts here. A worker restart kills the cycle it is running,
	# which leaves the issue leased with nothing behind it. Pause the queue first, wait for
	# the cycle to end, and then run `make restart-worker`.
	$(KUBECTL) rollout restart deploy/$(RELEASE)-web
	$(KUBECTL) rollout status deploy/$(RELEASE)-web --timeout=5m
	@echo
	@echo "  reach the dashboard with: make port-forward"
	@echo "  the worker still runs the old image. See: make restart-worker"

.PHONY: deploy-local-cronjob
deploy-local-cronjob: ## Install or upgrade the release in cronjob mode, with ephemeral worker Jobs
	# The same install as deploy-local with a second values file laid over it. That file
	# turns the worker Deployment off and the dispatcher CronJob on, drops the docker
	# socket, and sets the Act sandbox to local, because the Job pod is the boundary.
	#
	# LOCAL_PATHS is emptied on purpose. The Job pods hold an emptyDir at /app/var, so the
	# mirror and worktree roots stay at the chart defaults rather than a laptop path.
	@$(MAKE) --no-print-directory deploy-local \
		EXTRA_VALUES="--values $(CHART)/values-local-cronjob.yaml" LOCAL_PATHS=

.PHONY: dispatch-once
dispatch-once: ## Run the dispatcher once against the local cluster and print what it would start
	$(KUBECTL) create job --from=cronjob/$(RELEASE)-dispatch dispatch-manual-$$(date +%s)
	@echo "  watch it with: make k8s-jobs"

.PHONY: k8s-jobs
k8s-jobs: ## List the ephemeral worker Jobs and the dispatcher runs
	$(KUBECTL) get jobs -l app.kubernetes.io/name=sodbreak -o wide

.PHONY: restart-worker
restart-worker: ## Replace the worker pod, which ends the cycle it is running
	# `deploy-local` leaves this to you on purpose. The worker deployment uses the
	# `Recreate` strategy, so this stops the running pod before it starts the new one, and
	# a cycle in flight dies with it. The issue keeps its lease until the lease expires.
	#
	# Pause the queue from the dashboard and wait for the worker to read `paused` before
	# running this. The badge in the page header says when it has.
	$(KUBECTL) rollout restart deploy/$(RELEASE)-worker
	$(KUBECTL) rollout status deploy/$(RELEASE)-worker --timeout=5m

.PHONY: undeploy-local
undeploy-local: ## Remove the release and keep the stored records
	# The two PersistentVolumeClaims outlive the release, which is what `legacy-stack-down`
	# did. Delete the namespace to discard every record.
	$(HELM) uninstall $(RELEASE) --kube-context $(KUBE_CONTEXT) --namespace $(NAMESPACE)

.PHONY: port-forward
port-forward: ## Serve the dashboard on http://127.0.0.1:8000, and reconnect when the pod rolls
	# kubectl pins a forward to one pod even when given a Service, so every `make
	# deploy-local` kills it with "lost connection to pod". The loop starts a new forward
	# when that happens, so a forward left running in another terminal follows the
	# release. A bind failure is not retried: another forward already holds the port, and
	# `make port-forward-restart` is the way to replace it.
	# `|| true` because .SHELLFLAGS carries -e, and kubectl exits 1 on the lost connection
	# this loop exists to survive.
	@while :; do \
		$(KUBECTL) port-forward svc/$(RELEASE) $(FORWARD_PORT):80 || true; \
		if lsof -nP -iTCP:$(FORWARD_PORT) -sTCP:LISTEN >/dev/null 2>&1; then \
			echo "port-forward: something else holds port $(FORWARD_PORT). A stale forward? Run: make port-forward-restart"; \
			exit 1; \
		fi; \
		if ! $(KUBECTL) get svc/$(RELEASE) >/dev/null 2>&1; then \
			echo "port-forward: the release is not installed, so there is nothing to forward to"; \
			exit 1; \
		fi; \
		echo "port-forward: the pod went away, reconnecting in 2s"; \
		sleep 2; \
	done

.PHONY: port-forward-stop
port-forward-stop: ## Stop every kubectl forward of this release, wherever it was started
	# Scoped to kubectl forwards of this release rather than to whatever listens on the
	# port, so `make dev` on the same port is left alone. The bracket in `[k]ubectl` keeps
	# the pattern from matching the shell that runs this very line, which carries the
	# pattern in its own command line. It also takes the `make port-forward` loop that
	# started the forward, so the old loop cannot reconnect and fight the new one.
	-@pkill -f "[k]ubectl.*port-forward svc/$(RELEASE) $(FORWARD_PORT):80" && echo "stopped the old forward" || echo "no forward was running"

.PHONY: port-forward-restart
port-forward-restart: port-forward-stop ## Replace a stale forward with a fresh one
	@sleep 1
	@$(MAKE) --no-print-directory port-forward

.PHONY: k8s-logs
k8s-logs: ## Follow the logs from every pod in the release
	$(KUBECTL) logs -l app.kubernetes.io/name=sodbreak --all-containers --tail=200 --prefix --follow

.PHONY: k8s-ps
k8s-ps: ## Show what the release is running
	$(KUBECTL) get pods,svc,pvc

# ---------------------------------------------------------------------------------------
# Models
#
# Three sources supply a model name. A flag beats a variable, and a variable beats every
# file. So reading config/sodbreak.toml does not tell you what a run uses. These two targets
# ask the process instead. See docs/configuration.md.
# ---------------------------------------------------------------------------------------

# Which compose service `make legacy-stack-models` reads. `worker` is the one that carries a
# model credential.
MODEL_SERVICE ?= worker

.PHONY: list-set-models
list-set-models: ## Show every role, the model it reaches, and whether that model can start
	# This reads your own shell, which direnv fills from .envrc. A key you never exported
	# reads as unset here. Run `make legacy-stack-models` to read the container instead.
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

.PHONY: legacy-stack-models
legacy-stack-models: ## Read the role table inside the worker container, against the host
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
