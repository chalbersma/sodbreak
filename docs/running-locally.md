# Running locally

sodbreak runs on your machine in three layers. Each layer costs more to start than the one
above it, and each one answers a question the layer above cannot.

| Layer | Command | Needs | Holds data |
| --- | --- | --- | --- |
| Tests | `make test` | nothing | no |
| The web process | `make dev` | nothing | no |
| The whole stack | `make stack-up` | Docker | yes |

Start at the top. `make test` needs no container, no cluster, and no credential, because
`moto` mocks AWS in process and `TestModel` replaces every model call. Most work happens
there.

Move down when the question needs it. `make dev` renders every page against an empty memory
store, which is what a fresh install looks like. `make stack-up` runs the real stores, so a
cycle survives a restart and the dashboard shows history.

## The stack

`compose.yaml` at the repository root defines four services and two volumes.

```console
$ make stack-up      # build the images and start everything
$ make stack-logs    # follow every service
$ make stack-ps      # see what is running
$ make stack-down    # stop, and keep the records
$ make stack-reset   # stop, and discard the records
```

`dynamodb`
: DynamoDB Local, holding the records. It answers on host port 8001, because the web process
  already answers on 8000.

`minio`
: MinIO, holding one JSON Lines transcript per council and one patch per plan step. The
  browser console on port 9001 reads a stored transcript by hand.

`storage-init`
: One shot. It creates the table, the status index, and the bucket, then it exits. `web` and
  `worker` wait for it to succeed.

`web`
: The dashboard and the read-only JSON API, under gunicorn, on http://127.0.0.1:8000.

`worker`
: The queue poller. It claims a Jira issue and runs one cycle. Read the warning below before
  you start it.

Every published port binds to `127.0.0.1`, so nothing on your network reaches the stack.

## What it looks like

| Page | URL |
| --- | --- |
| Dashboard | http://127.0.0.1:8000 |
| OpenAPI document | http://127.0.0.1:8000/api/v1/openapi.json |
| MinIO console | http://127.0.0.1:9001 |

The MinIO user and password are both `sodbreaklocal`. So are the AWS keys the stack uses.
DynamoDB Local and MinIO accept any key, and boto3 refuses to sign a request with none, so
those values are literal rather than secret.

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

## Secrets

No credential appears in `compose.yaml`. Every one arrives as `${NAME:-}`, which reads your
shell environment, and direnv exports those values from `.envrc`. git ignores that file, and
a gitleaks hook scans every staged change.

An unset variable becomes an empty string rather than an error. The stores need no model
credential at all, so the stack starts with nothing set. The worker needs the credentials for
whatever `[models]` names, and `sodbreak llm check` reports which ones are missing.

:::{admonition} `make stack-config` prints your real tokens
:class: warning

That target resolves every `${VAR}`, so a token direnv exported appears in the output. Read
it at your terminal. Never paste it into an issue, a chat, or a log.
:::

## Two details that look like bugs

**A changed AWS key appears to empty the database.** DynamoDB Local names its database file
after the access key and the region unless it runs with `-sharedDb`. The compose file passes
that flag, so this cannot happen here. It will happen if you run the image by hand without
it.

**The worker mounts one path twice.** The `worker` service binds `${PWD}/var` at the
identical path inside the container. The Act sandbox mount is `--volume <root>:/work`, and
the **host** daemon resolves `<root>`. A path such as `/app/var` means nothing to the host
daemon, so it would mount an empty directory and the agent would read no code. Binding the
host path at the same path inside the container makes the two agree.

## What is not here

There is no Helm chart and no CloudFormation template. The plan carried both, and the
cloud path waits until a cloud deployment earns its place. `possible_todo.md` records what
that work would involve, and the application code needs no change for it: `boto3` reads
`AWS_ENDPOINT_URL_DYNAMODB` and `AWS_ENDPOINT_URL_S3` from the environment, so unsetting
those two variables is the whole switch to real AWS.
