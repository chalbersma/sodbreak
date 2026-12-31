# Running locally

sodbreak runs on your machine in four layers. Each layer costs more to start than the one
above it, and each one answers a question the layer above cannot.

| Layer | Command | Needs | Holds data |
| --- | --- | --- | --- |
| Tests | `make test` | nothing | no |
| The web process | `make dev` | nothing | no |
| The whole stack | `make legacy-stack-up` | Docker | yes |
| The same stack in a cluster | `make deploy-local` | Docker, k3d | yes |

Start at the top. `make test` needs no container, no cluster, and no credential, because
`moto` mocks AWS in process and `TestModel` replaces every model call. Most work happens
there.

Move down when the question needs it. `make dev` renders every page against an empty memory
store, which is what a fresh install looks like. `make legacy-stack-up` runs the real stores,
so a cycle survives a restart and the dashboard shows history. The bottom layer runs the same
images from the Helm chart, and it answers one question compose cannot: whether the thing
deploys. [Deploying](deploying.md) covers it.

This page covers the compose layer. Every target that drives compose says `legacy-`, because
the chart is the deployment path and a later branch deletes `compose.yaml`. Nothing here is
broken today.

## The stack

`compose.yaml` at the repository root defines six services and two volumes. Five of them
run. The sixth builds an image, and the note below explains it.

```console
$ make legacy-stack-up     # build the images and start everything
$ make legacy-stack-logs   # follow every service
$ make legacy-stack-ps     # see what is running
$ make legacy-stack-down   # stop, and keep the records
$ make legacy-stack-reset  # stop, and discard the records
```

`dynamodb`
: DynamoDB Local, holding the records. It answers on host port 8001, because the web process
  already answers on 8000.

`seaweedfs`
: The S3 compatible blob store, holding one JSON Lines transcript per council and one patch
  per plan step. The filer browser on port 8888 reads a stored transcript by hand. See
  [why this is not MinIO](#why-the-blob-store-is-not-minio) below.

`storage-init`
: One shot. It creates the table, the status index, and the bucket, then it exits. `web` and
  `worker` wait for it to succeed.

`web`
: The dashboard and the JSON API, under gunicorn, on http://127.0.0.1:8000. The stack sets
  `SODBREAK_AUTH_DEV_USER`, so every page request signs in as that address, as a platform
  admin, with no identity provider. That is why the port binds to `127.0.0.1` on purpose.
  See [the web UI](web.md) and [authentication](auth.md).

`worker`
: The queue poller. It claims a Jira issue and runs one cycle. Read the warning below before
  you start it.

Every published port binds to `127.0.0.1`, so nothing on your network reaches the stack.

### One more image, which runs nothing

`compose.yaml` carries a sixth entry, `sandbox`. It builds an image and defines no running
container, so a profile keeps it out of `docker compose up`. The worker starts one container
from that image per Act run and removes it afterward.

```console
$ make sandbox-build
```

`make legacy-stack-up` runs that target first, so a normal start needs no extra step. The
image has to exist on the host daemon, because the worker runs `docker run` against the
mounted socket.

A bare `docker compose up` skips this image, because the profile keeps it out. The worker
reads the image before its first poll and refuses to start when it is absent, so that
mistake costs one message rather than one cycle. See [the worker reads the image before it
polls](act.md#the-worker-reads-the-image-before-it-polls).

Every command in `act.allowed_commands` has to resolve inside that image. A name that
resolves nowhere costs a plan step, and the failure is quiet: the agent writes a correct
change and then reports that it could not run the tests. See
[the sandbox image](act.md#the-sandbox-image).

## What it looks like

| Page | URL |
| --- | --- |
| Dashboard | http://127.0.0.1:8000 |
| OpenAPI document | http://127.0.0.1:8000/api/v1/openapi.json |
| Blob browser | http://127.0.0.1:8888 |

The AWS keys the stack uses are both `sodbreaklocal`. DynamoDB Local and SeaweedFS accept any
key, and boto3 refuses to sign a request with none, so those values are literal rather than
secret. The blob browser needs no login at all.

:::{admonition} The worker mounts the Docker socket, and that grants control of your host
:class: danger

The Act stage starts a sandbox container per run, and `DockerContainer` does that by running
the `docker` executable. So the worker container needs `/var/run/docker.sock`. A process that
reaches that socket can start a privileged container, so it holds root on your host in
practice.

The sandbox exists because the harness documentation says its own allowlists are best effort
and not a security boundary. Mounting the socket works against that reason. The compose file
records the choice rather than hiding it.

Two ways to avoid it. Remove the `worker` service and run `sodbreak worker` on your host,
where Act reaches the daemon directly. Or leave the service stopped with
`docker compose up -d web`, which starts the stores and the dashboard alone.
:::

## Why the blob store is not MinIO

The plan named MinIO, and the first version of this stack used it. MinIO now gates its
container image behind a registry login. Docker Hub and quay.io both refuse an anonymous
pull. A stack that needs a login is not a stack you start from a clean clone, so the image
changed.

Three replacements were available, and two lost.

| Option | Why it lost |
| --- | --- |
| LocalStack | The community edition does not persist data. A restart empties the store. |
| The Bitnami MinIO archive | Bitnami froze it in August 2025. It receives no security update. |
| SeaweedFS | It won. It is public, maintained, and it persists to a volume. |

LocalStack lost on the point of the whole layer. This stack exists so a cycle survives a
restart, and persistence is a paid feature there. The Bitnami archive still works, and it
would have kept this page shorter. It also contradicts this project's own
`owasp-a06-vulnerable-components` target, which is an uncomfortable thing to ship in the
repository that scores itself against it.

Nothing in the application changed. `boto3` reads `AWS_ENDPOINT_URL_S3`, and only the value
moved.

## Secrets

No credential appears in `compose.yaml`. Every one reads your shell environment, and direnv
exports those values from `.envrc`. git ignores that file, and a gitleaks hook scans every
staged change.

Two forms read the shell, and the difference matters.

| Form | An unset variable sends |
| --- | --- |
| `NAME: ${NAME:-}` | an empty string |
| `NAME:` | nothing at all |

The `web` service uses the first form for its session key, because `web/app.py` treats a blank
key as absent. The `worker` service uses the second form for every name. An empty string beats
a mounted configuration file, so the first form there would hide the Jira site that
`config/sodbreak.local.toml` holds.

The stores need no model credential at all, so the stack starts with nothing set. The worker
needs the credentials for whatever `[models]` names, and `make list-set-models` reports which
ones are missing.

## Which model a run uses

A flag beats a variable, and a variable beats every file. So reading `config/sodbreak.toml`
does not tell you what a run uses. Ask the process.

```console
$ make list-set-models
```

That target prints three sections. The first names the configuration files the loader found.
The second lists every role, the model it reaches, the backend behind that model, and whether
the backend can start. The third reports the credential state of each backend a role names. It
prints no credential, only the variable name and its state.

The target exits non-zero when a backend cannot start, so CI can run it as a preflight check.

Two more commands sit behind it. `sodbreak llm list` prints every backend the package ships,
with the variable behind each credential. `sodbreak llm check --all` widens the credential
report past the backends a role names.

:::{admonition} The host and a container can disagree
:class: warning

`make list-set-models` reads your own shell. A container resolves its own values, because
compose forwards a named list of variables rather than the whole environment. The `web`
service receives no model credential and the `worker` service receives every one. So the
dashboard can report every role as unready while your terminal reports every role as ready.

Read the container instead with `make legacy-stack-models`. It runs the same role table inside
a throwaway `worker` container, so the worker does not have to be up.
:::

## Private values

The Jira site, the project key, the epic, and the forge coordinates are private rather
than secret. This repository is public, so the tracked configuration file leaves each one
blank. Put yours in a file git ignores.

```console
$ cp config/sodbreak.local.toml.example config/sodbreak.local.toml
$ $EDITOR config/sodbreak.local.toml
$ make legacy-stack-up
```

Both the `web` service and the `worker` service mount `config/` read only, so a container
reads that file at run time. `.dockerignore` drops every `*.local.toml` from the build
context, so no image carries a private value. An image can be pushed, and a mount cannot.

A `SODBREAK_` variable beats the file. See [the configuration page](configuration.md) for the
full key list.

:::{admonition} A variable reaches a container only if its service names it
:class: warning

Compose forwards nothing by default. A variable your shell holds reaches a container only
when the service block lists the name. Both services list every private name, so
`SODBREAK_JIRA_URL` from `.envrc` reaches both.

Two rules follow. Run `make legacy-stack-up` from the shell direnv loaded, because compose
reads the shell that starts it. And restart after you export a new value, because a running
container keeps the environment it started with.

The web service lists no Jira credential on purpose. `create_app` builds its feedback channel
with no client, so the dashboard never calls Jira. A human answer lands in the record store,
and the worker posts it on the next poll. So the Settings page reports `jira_token` as null in
that container even when your shell holds one.
:::

:::{admonition} `make legacy-stack-config` prints your real tokens
:class: warning

That target resolves every `${VAR}`, so a token direnv exported appears in the output. Read
it at your terminal. Never paste it into an issue, a chat, or a log.
:::

## Three details that look like bugs

**The first start takes about a minute.** SeaweedFS runs four components in one container: a
master, a volume server, a filer, and the S3 gateway. The gateway logs `wait to connect to
filer` until the master elects itself leader, which takes about 40 seconds. `storage-init`
retries 40 times, and it bounds each attempt at 20 seconds, so it covers this with room to
spare. A start here reaches `storage ready after attempt 9`.

Every attempt before that one prints a `botocore.exceptions.EndpointConnectionError`
traceback against `http://seaweedfs:8333`, followed by `waiting for the stores, attempt
<n>`. That traceback is the normal start, not a failure. Read the last line instead. The
service exits 0 on success, and `web` and `worker` wait on
`service_completed_successfully`, so neither starts against a store that never answered.
`blobs_created: false` and `records_created: false` in the final JSON mean the bucket and
the table already existed, which is what a second start reports.

**A changed AWS key appears to empty the database.** DynamoDB Local names its database file
after the access key and the region unless it runs with `-sharedDb`. The compose file passes
that flag, so this cannot happen here. It will happen if you run the image by hand without
it.

**The worker mounts one path twice.** The `worker` service binds `${PWD}/var` at the
identical path inside the container. The Act sandbox mount is `--volume <root>:/work`, and
the **host** daemon resolves `<root>`. A path such as `/app/var` means nothing to the host
daemon, so it would mount an empty directory and the agent would read no code. Binding the
host path at the same path inside the container makes the two agree. The `config` mount
repeats the path for a different reason. The worker runs with `working_dir: ${PWD}`, so it
resolves a relative path such as `config/sodbreak.toml` against that directory.

**A symlinked checkout breaks the worktree.** bash sets `PWD` to the path you typed, so a
`cd` through a symlink leaves a logical path there. The mount above then names a path the
container cannot resolve, because the symlink does not exist inside it. git turns that into
a failure, because a worktree records an absolute path in two files. A cycle writes a
`gitdir:` pointer nobody can follow, and the next cycle reports `not a git repository` and
refuses the worktree it wrote itself. The `Makefile` sets `export PWD := $(shell pwd -P)`,
which resolves every symlink before compose reads the value. Run `git worktree repair
var/worktrees/*/*` once to fix a tree an earlier run already wrote. That command rewrites
the pointers and deletes nothing.

## What is not here

There is a Helm chart now. `deploy/helm/sodbreak` runs the same images in a cluster, and
[Deploying](deploying.md) covers it. `make cluster-up` and `make deploy-local` bring it up on
k3d against your own daemon. The chart is the deployment path, and this compose stack is the
inner loop that a later branch removes.

Running both at once is the one thing to avoid. Two workers read the same Jira queue, and both
write the same mirror and worktree directories under `var/`. Stop one before you start the
other.

There is still no CloudFormation template and no Terraform module. A cloud install needs the
table, the index, the bucket, and a role, and nothing creates those yet. `possible_todo.md`
records what that work would involve. The application code needs no change for it: `boto3`
reads `AWS_ENDPOINT_URL_DYNAMODB` and `AWS_ENDPOINT_URL_S3` from the environment, so unsetting
those two variables is the whole switch to real AWS.
