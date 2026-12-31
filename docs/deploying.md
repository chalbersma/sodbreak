# Deploying

`deploy/helm/sodbreak` runs sodbreak in Kubernetes. It installs the same processes
[the local stack](running-locally.md) starts with compose, and it is the deployment path.
compose stays for now as the fast inner loop, and a later branch removes it.

| What | Command | Needs |
| --- | --- | --- |
| Render and lint the chart | `make helm-lint` | helm |
| A local cluster | `make cluster-up` | Docker, k3d |
| Install into it | `make deploy-local` | the images, and your shell |
| Reach the dashboard | `make port-forward` | the release |

Every command here needs `make tools-deploy` first. That installs helm, kubectl and k3d from
`mise.deploy.toml`, which is an `MISE_ENV` file rather than the default one. The targets run
each tool through `mise exec` for that reason. A bare `helm` on your path is a version nobody
pinned, and the pinned one carries security fixes.

## What the chart installs

Four Deployments, two of them optional, and one initContainer that runs on the two that matter.

`sodbreak-web`
: The dashboard and the read only JSON API. One replica locally, more in a cloud. Readiness
  and liveness probes read `/api/v1/health`.

`sodbreak-worker`
: The poller. It claims one Jira issue at a time and runs a cycle. One replica, with
  `strategy: Recreate`, and no probe, because it serves no port.

`sodbreak-dynamodb` and `sodbreak-seaweedfs`
: The two local stores. Both are off by default, because a cloud install uses real DynamoDB
  and real S3. `values-local.yaml` turns them on.

`storage-init`
: An initContainer on the web and worker pods. It runs `sodbreak storage init` until the table
  and the bucket answer.

Kubernetes has no `depends_on`, so the wait is an initContainer rather than compose's one shot
service. `sodbreak storage init` creates nothing that already exists, so running it on every
pod start is safe. An initContainer also covers a pod rescheduled a week after the install,
which a Helm hook Job does not.

## The three values files

`values.yaml`
: The defaults, and they are the cloud safe ones. Both emulators off, no socket, no host path.

`values-local.yaml`
: compose.yaml translated. Both emulators on, local image tags, `pullPolicy: Never`, and the
  docker socket mounted. `make deploy-local` reads it.

`values-eks.yaml`
: The cloud shape. **No cluster has ever installed this file.** `make helm-lint` renders it,
  which proves the templates accept it and nothing more. Read every value in it as a proposal.

`make helm-lint` runs `helm lint` and then renders each file. It is the gate before anything is
applied, and it is the only check `values-eks.yaml` gets.

## A local cluster

```console
$ make cluster-up      # create the k3d cluster
$ make image-load      # build the images and import them
$ make deploy-local    # install or upgrade the release
$ make port-forward    # dashboard on http://127.0.0.1:8000
$ make port-forward-restart  # replace a forward another terminal left behind
$ make k8s-ps          # pods, services, claims
$ make k8s-logs        # follow every container
$ make undeploy-local  # remove the release, keep the records
$ make cluster-down    # delete the cluster and everything in it
```

`make deploy-local` reads your shell for every credential and every private setting, and
forwards each one with `--set-string`. direnv fills that shell from `.envrc`, which git ignores.
So no token reaches a tracked file. The recipe line is silent on purpose: make prints a command
before it runs it, and this one would print every token.

**Do not run the compose stack and the chart at the same time.** Both workers read the same Jira
queue, and both write the same mirror and worktree directories under `var/`. Run
`make legacy-stack-down` first.

### A deploy key needs ssh in the worker image

A project that fetches over SSH with a deploy key runs `ssh` from the worker pod, so
`docker/Dockerfile` installs `openssh-client` beside git. The key itself is written under
`var/keys/` for the length of the worker's life and removed when the fleet drops or rebuilds
the project. See [forge access](projects.md#forge-access).

### Why cluster-up forwards two host paths

A k3d node is itself a container, and it runs containerd rather than Docker. So the node has no
docker socket and no checkout. `make cluster-up` forwards both from your machine:

```text
--volume /var/run/docker.sock:/var/run/docker.sock
--volume $(PWD)/var:$(PWD)/var
```

The worker pod then mounts both off the node. The daemon the worker reaches is therefore the one
on your machine, which is the same daemon `make sandbox-build` built the sandbox image into.

On Colima the first path does not exist on your Mac, and that is correct. The daemon that
creates the node container lives in the Colima virtual machine, and it resolves the path there.
The second path works for the same reason: Colima mounts your home directory into that machine
at the identical path.

### Why the checkout path repeats itself

`make deploy-local` passes four values this file cannot hold, because only make knows where the
checkout is:

```text
--set-string worker.hostPaths[0].path="$(PWD)/var"
--set-string worker.hostPaths[0].mountPath="$(PWD)/var"
--set-string config.SODBREAK_FORGE_MIRROR_ROOT="$(PWD)/var/mirrors"
--set-string config.SODBREAK_FORGE_WORKTREE_ROOT="$(PWD)/var/worktrees"
```

The path and the mount path are equal, and that is the point. The Act sandbox mount is
`--volume <root>:/work`, and the docker daemon resolves `<root>` rather than the pod. A path
such as `/app/var` means nothing to that daemon, so it would mount an empty directory and
the agent would read no code. git turns the mismatch into a failure rather than into an empty
directory, because a worktree records an absolute path in two files. A `gitdir:` pointer
written under one path is unreadable under the other, and the next cycle reports
`not a git repository`. [The local stack](running-locally.md) explains the same rule for
compose, symlinked checkout included.

## What a cluster changes

### No configuration file is mounted

compose mounts `./config` into every container, so `config/sodbreak.local.toml` reaches the
process without entering an image. A cluster has no host checkout, so the chart mounts nothing.
The tracked `config/sodbreak.toml` stays baked into the image and still supplies every default.
Every private name travels as a ConfigMap key, and every credential as a Secret key.

This is also why `worker.workingDir` stays empty. compose sets `working_dir: ${PWD}` and then
mounts the host config directory at the matching path, so the worker still finds a file. Point
the chart at the checkout path and the worker finds none. It starts on the model defaults alone
and then refuses with `a configured role cannot reach its model backend`, which names nothing
about a directory.

### A blank value is absent rather than empty

`templates/configmap.yaml` skips an empty value, and `templates/secret.yaml` does the same. So a
key left blank in a values file is absent from the container environment rather than present and
empty.

The rule matters because an empty string beats the configuration file. A Jira site in
`config/sodbreak.toml` would lose to a variable nobody set, and the worker would refuse to start
for a reason no file explains. compose keeps the same property with the bare `NAME:` form.
[Configuration](configuration.md) says what the order is.

### The uid is written down

`podSecurityContext` names uid 10001, which is the user `docker/Dockerfile` creates.
`runAsNonRoot: true` alone is not enough: the image names its user `sodbreak`, the kubelet
cannot read a name, and it refuses the container with `image has non numeric user (sodbreak),
cannot verify user is non-root`. The pod then sits in `CreateContainerConfigError` until
somebody reads the event.

`fsGroup` is the same number, and that is what makes a PersistentVolumeClaim writable. A claim
arrives owned by root.

### A ConfigMap change rolls the pods

Both Deployments carry `checksum/config` and `checksum/secret` annotations. `helm upgrade`
rewrites them when either object changes, which rolls the pods. Without them the pods keep
running the previous environment until something else restarts them. The chart has no
dependencies for that reason, and needs no Reloader.

## The docker socket, and what it costs

`worker.dockerSocket.enabled` mounts the node's `/var/run/docker.sock` into the worker pod. It
is off in `values.yaml` and on in `values-local.yaml`.

A process that reaches that socket can start a privileged container, so it holds root on the
node in practice. The Act sandbox exists because the harness treats its own allowlists as best
effort rather than as a security boundary, and a socket mount works against that reason. The
trade is acceptable on a machine you own. It is not acceptable on a shared cluster.

So `values-eks.yaml` sets `worker.enabled: false`, and the open item is the sandbox.
`act.sandbox = "kubernetes"` claims a pod from a warm pool and needs no socket.
`KubernetesSandbox` accepts no volume parameter, so the per run worktree mount has no equivalent
yet, and that branch of `sandbox_capability()` has never run. Until it does, a cloud install
serves the dashboard and the read only API alone. [The Act stage](act.md) covers the sandbox in
full.

## Two worker modes

`worker.mode` picks how the worker runs.

`deployment`
: The default, and what every section above describes. One long lived poller, one replica,
  `strategy: Recreate`, and on a laptop the node's docker socket for the Act sandbox.

`cronjob`
: No poller. A CronJob runs `sodbreak dispatch` on `dispatch.schedule`, and each run starts
  one ephemeral Job per unit of outstanding work. The Job pod is the Act sandbox boundary,
  so it mounts no socket and no service account token, and the ConfigMap sets the sandbox to
  `local`. The chart renders the CronJob, a namespace scoped Role and RoleBinding for the
  release's ServiceAccount, and an optional NetworkPolicy over the Jobs. `values-eks.yaml`
  runs this mode, and `make deploy-local-cronjob` lays `values-local-cronjob.yaml` over the
  local install to run it on k3d. See [the dispatcher](dispatch.md).

A redeploy in cronjob mode touches no running Job, which is the whole point: `make
deploy-local-cronjob` rolls nothing but the web pod, and a cycle in flight finishes in the
pod it started in.

## Real AWS

Unsetting two variables is the whole switch. The application never passes `endpoint_url` to
boto3. It reads `AWS_ENDPOINT_URL_DYNAMODB` and `AWS_ENDPOINT_URL_S3` from the environment
instead, and boto3 reaches real AWS when neither is set. `templates/configmap.yaml` emits those
two keys only when an emulator is on, so a file with both emulators off sets no endpoint at all.
No application code changes.

Three things a cloud install needs that the chart does not create:

- **The table and the bucket.** `storageInit.enabled: false` in `values-eks.yaml`. A pod that
  creates them needs a larger grant than the records need. A CloudFormation stack or a
  Terraform module owns them, and neither exists yet.
- **An identity.** `serviceAccount.annotations` carries the IRSA role ARN. EKS Pod Identity
  reads nothing from there and needs an association created outside the chart. Either way the
  role needs DynamoDB access to the one table and S3 access to the one bucket.
- **A Secret.** `secrets.existingSecret` turns the chart's own Secret template off and points
  every `secretRef` at a Secret something else wrote, such as an External Secrets operator.

The dashboard authenticates every request. A page needs a session an OIDC login opened, and an
API call needs a bearer token, so an Ingress publishes nothing a stranger can use. It does
need the issuer and the client id in `config`, the client secret in the Secret, and the first
admins in `SODBREAK_AUTH_ADMINS`, or every page answers with a login redirect nobody can
follow. Three more secrets belong in the same Secret: `SODBREAK_API_TOKEN_KEY` signs the API
tokens, `SODBREAK_SECRETS_KEY` encrypts the per project secret store, and
`SODBREAK_OIDC_CLIENT_SECRET` completes the login. The local values set
`SODBREAK_AUTH_DEV_USER` instead, which signs every request in as an admin, and `NOTES.txt`
warns on every install that such a release must stay behind `make port-forward`. See
[authentication](auth.md).
