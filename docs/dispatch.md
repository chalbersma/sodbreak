# The dispatcher, and ephemeral workers

A worker can run two ways. The first is the one every other page describes: one long lived
process polls every project round robin, holds the node's docker socket so the Act sandbox
can start a container beside it, and dies with the cycle it is running whenever it is
restarted. The second is this page. A CronJob runs `sodbreak dispatch` every few minutes,
and each run starts one Kubernetes Job per unit of outstanding work. Each Job runs
`sodbreak worker --project <id> --ephemeral` with one unit flag, claims its unit through the
ordinary lease, runs it in its own pod, and exits.

`worker.mode: cronjob` in the Helm chart picks the second. `values-eks.yaml` uses it, because
it is the mode that needs no docker socket, and `make deploy-local-cronjob` runs it on the
local cluster.

## One unit, one Job

A unit is one of four things: an ask a person queued on a cycle, a Jira issue a worker may
claim now, a score a person requested, or the framework groom. The dispatcher lists them per
project in the order a polling worker would take them, asks first, then issues, then scores,
and adds a groom only when a project has nothing else waiting and no groom Job of its own is
still on the cluster.

Every Job carries labels naming the project, the unit kind, and the unit, and its name is
deterministic: `sodbreak-<project>-<kind>-<unit>-<hash>`, cut to a DNS label with a six
character hash of the full identity, so two units that cut to the same slug still get two
names. A unit whose Job is still on the cluster is not started again.

The Job runs the worker image with one unit flag:

```console
$ sodbreak worker --project payments --ephemeral --issue PAY-412
$ sodbreak worker --project payments --ephemeral --ask 32dc1982
$ sodbreak worker --project payments --ephemeral --score ALL
$ sodbreak worker --project payments --ephemeral --groom
```

The same commands run from a laptop against the real stores, which is also how a person
reruns one issue by hand. A run reports `unit` when it ran the unit, `nothing_to_do` when
the claim found nothing, and `paused` when the project's queue is held.

## The lease is the mutex

The dispatcher does not decide who runs what. The Job does, through the same conditional
write a polling worker uses: `WorkQueue.claim` for an issue, `claim_one` on the ask and
score queues for the other two. Two dispatcher runs that overlap, or a Job started twice,
race on nothing worse than that write. The loser claims nothing and exits with
`nothing_to_do`. Skipping a unit whose Job is in flight is thrift, not correctness.

A lapsed lease is returned to the queue before the units are listed, so an issue a dead Job
left behind runs again on the next dispatcher run rather than after the lease timeout alone.
A Job that dies between the claim and the first stage leaves its issue `leased`; one that
dies mid-cycle, which is what a pod eviction or `activeDeadlineSeconds` does, leaves it
`running`. Both are read, because the lapsed lease is the only sign either way. The cycle
that worker was running is closed as `failed` at the same time, and its running stage
carries a sentence naming the dead worker, so the dashboard stops reading `running` on a
cycle nothing will ever finish and an ask queued on it stops waiting. The issues recovered
this way appear in the dispatcher's heartbeat note as `recovered IS-123`.

## One Job per issue, whatever it runs

A turn and a cycle work in one branch, and a turn takes no issue lease. A polling worker
runs one unit after another, so the question never arose. Two Jobs could push to one branch
from two pods, so the dispatcher keeps the rule by hand: an ask on an issue's last cycle and
that issue never leave one run together, the ask going first as a poll would take it; an
issue whose turn Job is in flight waits; and an ask whose issue Job is in flight waits, even
before that Job has claimed the lease. Every Job that works in an issue's branch carries that
issue as the `sodbreak.dev/issue` label, so the next run reads the rule off the cluster.

## Two caps, and the cluster cap wins

`dispatch.max_jobs` bounds Jobs in flight across every project. Each project is bounded by
its own `max_jobs`, when a platform admin set one on the project record, and by
`dispatch.max_jobs_per_project` otherwise. Units are taken round robin across projects, one
each, so a project with a hundred issues cannot fill every slot while another waits. With
four projects at two each and `max_jobs = 4`, four Jobs start, one per project, and the rest
wait for the next run.

The per project cap is an admin's field rather than an owner's, because a Job is cluster
capacity every project shares. The project settings page shows it to owners with the same
`platform default` or `this project` badge the models tab uses, renders the form for an
admin, and `sodbreak project update <id> --set max_jobs=3` writes it from a terminal, with
`--set max_jobs=null` clearing it.

## The Job pod is the sandbox boundary

A polling worker starts a docker container per Act run. A Job pod has no docker daemon, so
the Job runs `act.sandbox = local`, which the chart sets in the ConfigMap for this mode, and
the pod itself is the boundary. Four things make that acceptable where it was not for a long
lived worker.

1. The pod is single purpose and dies with the unit. Nothing an agent leaves behind outlives
   the Job.
2. The pod mounts no docker socket and no service account token, and its `var` directory is
   an `emptyDir`, so the mirror and the worktree are cloned fresh from origin and discarded.
   A branch's truth is what origin holds, and the uncommitted edits of a failed run are gone
   with the pod.
3. The worker drops the platform credentials from its own environment once its clients hold
   them, so the agent's shell inherits the sandbox secrets and nothing else. See
   [the environment scrub](#the-environment-scrub).
4. `dispatch.networkPolicy` can narrow the pod's egress to the stores, DNS, the forge, Jira,
   and the model providers. It is off by default, because a cluster with no policy controller
   would accept the object and enforce nothing.

The `FileSystem` denied patterns, the tool result redaction, and the transcript redaction all
apply unchanged. `act.sandbox = "kubernetes"`, the agent-sandbox warm pool, remains the
stronger boundary for the agent itself and is recorded as a follow-up in `possible_todo.md`.

## The environment scrub

Every client an ephemeral worker needs is built before the first unit runs, and each holds
its credential in memory: the Jira client, the forge client, the workspace manager, the model
registry. So the worker then removes from its environment every secret field's variable,
every name ending in `_TOKEN`, `_SECRET`, `_PASSWORD`, or `_DEPLOY_KEY`, the git credential
helper's variable, and the Bedrock bearer token. The model provider keys stay, because
pydantic-ai reads them at request time for the worker's own calls, and the local sandbox's
shell therefore sees them as it does on any laptop. `dispatch.scrub_environment = false`
turns the scrub off.

## The dispatcher is the fleet's heartbeat

Ephemeral workers come and go. A finished one removes its own heartbeat, and a dead one
leaves a `stopped` record with its last word. The dispatcher writes one heartbeat as
`dispatcher` after every run, with the schedule as its interval and a note saying how many
Jobs it launched, how many were in flight, and which projects it skipped and why. The worker
badge in the header then reads `idle` while the dispatcher runs on time, `running` while any
Job's heartbeat is fresh and names an issue, and `down` only when the dispatcher's own record
goes stale. The platform settings page lists every heartbeat, which in this mode is the
dispatcher and the Jobs in flight.

## What the chart renders

In `worker.mode: cronjob` the worker Deployment is not rendered and three templates are: the
CronJob, a Role and RoleBinding that let the release's ServiceAccount list, create, and
delete Jobs in its namespace, and an optional NetworkPolicy over the Jobs. The ConfigMap
gains the Job pod shape as JSON, `SODBREAK_DISPATCH_JOB_TEMPLATE`, rendered from
`dispatch.job` and the shared pod values, so every deployment detail stays in Helm values
rather than in Python, plus the caps, the deadlines, the namespace, and the sandbox override.

```console
$ make deploy-local-cronjob    # the local cluster in cronjob mode
$ make k8s-jobs                # the Jobs and the dispatcher runs
$ make dispatch-once           # start one dispatcher run now rather than at the next slot
$ sodbreak dispatch --dry-run  # from a laptop: what a run would start, reaching no cluster
```

The CronJob needs the `kubernetes` client in the image. `docker/Dockerfile` installs the
`cluster` extra in its builder stage, so both images carry it, and `make image-load` rebuilds
them. A worker image built before that change fails the first dispatcher run with a message
naming the extra.
