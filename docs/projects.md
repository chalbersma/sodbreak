# Projects

One deployment serves several projects. Each project has its own Jira queue, its own
repository, its own maturity rule, its own members, and its own overrides of the global
model and budget tables. One worker serves every enabled project, and every page and every
API path carries the project id.

## The record is the truth

A project is a `PROJECT#<id>/CONFIG` record in the store, beside the `META` record the engine
writes every cycle. Keeping the two apart matters: an owner's edit must not race the engine.

The TOML file still exists, and it seeds the first project. The web process and the worker
both call the seed at startup, with a conditional write, so two processes starting together
write it once. After that the record is the truth, and a change on the project settings page
or through `sodbreak project` reaches the next cycle without a restart. `sodbreak project
seed` writes the first project from a terminal, for a deployment that wants the record before
either process starts.

The catalog refuses two things with a sentence.

- No two enabled projects share a Jira project key. `WORK#<issue_key>` and
  `reports/<issue_key>/` carry no project id, so two projects on one key would share every
  work record.
- A project that can run names a repository. The workspace manager defaults the organization
  and the repository to `local/repo` when both are empty, so two such projects would share one
  mirror on disk. Two projects naming the same repository share a mirror on purpose.

## URLs

Every project page sits under `/p/<project_id>/`, and every project API path under
`/api/v1/projects/<project_id>/`. The platform pages sit at the root: `/` is the platform
dashboard with one card per visible project, `/queue/` gathers the running and blocked cycles,
the queued and leased work, the open questions, and the waiting asks across every project the
principal may read, and `/settings/` is the platform settings an admin reads.

A cycle, a council, a work item, or a question that belongs to another project reads as
absent under this one, so a URL cannot reach across projects by guessing an id.

## Roles

| Role | May |
| --- | --- |
| `watcher` | read every page and every endpoint of the project |
| `actor` | everything a watcher may, and run things: requeue, start, release, answer a question, request a score, request a ticket, ask a cycle for anything, reject a cycle, rebase |
| `owner` | everything an actor may, and configure the project: its Jira and forge coordinates, its rules, its members, its model and budget overrides, its targets, and its secrets |

A platform admin holds every right in every project and needs no entry in the ACL. An owner
grants and revokes roles on the members tab, or with `sodbreak project grant <id> <email>
<role>`. A grant works before the person's first login.

## What an owner configures

The project settings page at `/p/<id>/settings/` carries six tabs, and `sodbreak project`
reaches every one of them.

project
: The name, the Jira site, project key, epic, framework issue type, and product, the forge
  kind, coordinates, default branch, and branch prefix, and the rules: pass level, promotion
  quorum, cycles, blocking failures, confirmation, and demotion cycles.

members
: The ACL. One row per user id and role.

targets
: The shipped library, with the project's overrides laid over it. An owner adds or replaces a
  target by pasting a markdown file with frontmatter, which `parse_target` validates the same
  way the shipped library is validated, and disables a shipped target by id. The worker reads
  the overlaid registry for every cycle and every requested score.

models
: The council seats table the platform settings page shows, for this project, with one
  column added. Every role the project runs lists with the model it reaches, the backend it
  lands on, whether this process can start it, and the unset value that would fix a seat
  that cannot. The added column says where the model came from. `platform default` means
  the role reads the global `[models]` table. `this project` means an owner named a model
  for this project alone, and the row shows the platform default it replaced beside it. The
  settings the worker derives lay the overrides over the global table, so a project can run
  a cheaper actor without touching the file.

budget
: Any field of `[budget]`, overlaid the same way. An unknown field is refused, and the merged
  budget validates as a whole.

secrets
: See below.

Every write button renders only when the principal holds the role. The server rule is the
control, and the button is a convenience.

## Secrets

A project secret is a value the project's runs need and nobody should read back: a Jira
token, a forge token, an API key for a tool the Act sandbox calls. The store holds it as a
Fernet token encrypted with `SODBREAK_SECRETS_KEY`, which reads from the environment alone.
Several keys joined by a comma, newest first, is how a rotation works: `sodbreak secret
rotate-key` re-encrypts every secret with the first key, and the old key can then leave the
variable. `sodbreak secret new-key` prints a fresh key.

An owner sets a value on the secrets tab or with `sodbreak secret set NAME`, which reads the
value from standard input, from a named environment variable, or from a prompt, and never
from an argument. Nobody reads a value back. The page and `sodbreak secret list` print names,
kinds, and write times.

Four names replace a global credential when a project holds them: `JIRA_USER`, `JIRA_TOKEN`,
`GITHUB_TOKEN`, and `BITBUCKET_TOKEN`. A project with its own `JIRA_TOKEN` reaches its own
Jira site, and every other project keeps the one the environment supplies. Those run on the
host, in the Jira client and the push, and never enter the sandbox.

A secret marked *expose to sandbox* reaches the Act container as an environment variable of
the same name. Three things keep it there. The container's `FileSystem` capability denies
`.env`, `*.pem`, `*.key`, `secrets*`, and `/run/secrets/**`, so a secret file is unreadable
rather than only unwritable. A tool result guardrail redacts every exposed value before the
model reads it, so an `echo` cannot put the value in the message history. And the executor
redacts the transcript, the stage record, and the saved conversation against the same values
before anything durable holds them. See [the Act stage](act.md#a-project-secret-stays-out-of-every-record).

## The fleet

`sodbreak worker` builds one project worker per enabled project that names a Jira site and
an epic, from that project's own settings and its overlaid target registry, and polls them
round robin. The first project with work claims one unit and ends the poll, and the next
poll starts after it, so a busy project cannot starve a quiet one. A project whose Jira does
not answer is held for its own backoff, and the others keep polling.

The fleet re-reads the catalog every `worker.catalog_refresh_polls` polls. A project whose
configuration, secrets, or target overrides changed is rebuilt, a disabled project drops out,
and a new one joins, all without a restart. A project that cannot be built, such as one whose
forge has no token, is skipped and logged once per version, and the worker heartbeat names
it, so one owner's mistake stops nobody else. `--project <id>` pins the fleet to one project.

The heartbeat carries the list of projects the fleet serves and the project of the issue
running now, and a turn or a score a worker claims records the worker that took it.

## The command line

`sodbreak project` lists, shows, creates, and changes projects, with `--set path=value` for
any field. `sodbreak secret` sets, lists, deletes, and rotates. `sodbreak user` grants admins
and mints tokens. Every other command that acts on a project resolves it through the catalog:
`--project <id>` names one, a store with exactly one enabled project picks it, a store with
several refuses to guess, and an empty store falls back to the TOML. See
[the command line tools](cli.md).

## Migrating an older store

Records an older build wrote carry no project id on their work items, questions, asks, and
council runs. `sodbreak storage migrate` stamps the configured project onto them, so the
project bound pages show them. Every refresh of the work queue stamps the project as well, so
a live item picks it up on the next poll with no migration.
