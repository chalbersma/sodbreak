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

Two `[forge]` values never come from the record: `mirror_root` and `worktree_root`. They say
where this process keeps its bare mirrors and its worktrees, which is a fact about the
process and not about the project. A record seeded on a laptop, or by a worker that ran with
a host mount, would otherwise carry that machine's paths to every ephemeral Job, which has an
empty directory of its own. The seed leaves them at their defaults, and
`Settings.for_project` keeps the running process's values whatever the record holds.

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
: Every field of `[budget]`, with the value this project runs under, the sentence that says
  what it bounds, and the same `platform default` or `this project` badge the models tab
  uses, with the replaced platform value beside an override. An unknown field is refused,
  and the merged budget validates as a whole.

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

Six names replace a global credential when a project holds them: `JIRA_USER`, `JIRA_TOKEN`,
`GITHUB_TOKEN`, `BITBUCKET_TOKEN`, `FORGE_DEPLOY_KEY`, and `FORGE_KNOWN_HOSTS`. A project
with its own `JIRA_TOKEN` reaches its own Jira site, and every other project keeps the one
the environment supplies. Those run on the host, in the Jira client and the push, and never
enter the sandbox. The secrets table names the role each one plays.

## Forge access

A project reaches its repository twice. git fetches and pushes, and the forge API opens the
pull request. The **Forge access** card on the settings page shows which credential does
each, with the same badges as the models tab: `platform default` when the credential comes
from the environment, `this project` when the project holds its own, and `cannot start`
with a sentence when the pairing cannot work. An owner sets a narrower credential from the
card, and anyone who may run things presses **Check access** to prove it reaches the
repository before a cycle depends on it.

Three credential shapes exist.

A repository scoped token
: A GitHub fine grained token with contents and pull requests write on one repository, a
  Bitbucket Cloud repository access token, or a Bitbucket Data Center HTTP access token.
  Stored as `GITHUB_TOKEN` or `BITBUCKET_TOKEN`, it carries both git over HTTPS and the
  API, so it is the whole answer on its own. The card fixes the name by `forge.kind`, so an
  owner pastes a value and never has to know it.

A deploy key
: An SSH private key with write access on the repository, stored as `FORGE_DEPLOY_KEY`. It
  carries git over SSH alone. The API still needs a token, this project's or the
  platform's, so a deploy key always pairs with one. With the key set and `forge.repo_url`
  empty, git clones the SSH form of the URL. A configured HTTPS `repo_url` beside a key is
  refused with a sentence rather than having one of them ignored. The worker runs ssh with
  that key and nothing else, against a private `known_hosts`, and never accepts an unknown
  host.

  **Bitbucket Cloud access keys are read only.** They can fetch and never push, so a cycle
  would die at its first push. The card says so and offers no key form on Cloud. Deploy keys
  with write access exist on GitHub and on Bitbucket Data Center.

Known hosts
: `github.com` and `bitbucket.org` host keys ship with sodbreak, read from each forge's own
  publication. A self hosted forge is not there, so its owner pastes the `known_hosts` lines
  as `FORGE_KNOWN_HOSTS`, and the card offers that form only when `forge.base_url` names a
  host of its own.

**Check access** runs two probes and reports two sentences. git asks the remote for the
default branch with the project's git credential, through a key written to a temporary
directory and removed again. The forge API reads the repository with the project's token.
`sodbreak project forge-access <id>` prints the same picture from a terminal, and `sodbreak
project forge-check <id>` runs the same probes and exits 3 when one fails. The worker runs
the same check before it builds a project, so a pairing that cannot work sets the project
aside with the sentence in the heartbeat rather than failing at the first fetch.

A secret marked *expose to sandbox* reaches the Act container as an environment variable of
the same name. It also says **which runs** may read it: Act cycles (the Act stage, its
repair pass, a requested turn, and a rebase), ops errands, or report and ticket errands, in
any combination. An ops tool's key ticked for ops errands alone never enters an Act cycle's
container, so a pull request cannot carry it out of the system, and a key an Act cycle needs
can stay out of the errands that read the repository and write to Jira. The secrets table
shows the runs each value reaches, and `sodbreak secret set --use ops` sets them from a
terminal. A secret set before this choice existed reaches every run, as it did. Three things
then keep an exposed value inside the container it reached. The container's `FileSystem` capability denies
`.env`, `*.pem`, `*.key`, `secrets*`, and `/run/secrets/**`, so a secret file is unreadable
rather than only unwritable. A tool result guardrail redacts every exposed value before the
model reads it, so an `echo` cannot put the value in the message history. And the executor
redacts the transcript, the stage record, and the saved conversation against the same values
before anything durable holds them. See [the Act stage](act.md#a-project-secret-stays-out-of-every-record).

## How many Jobs a project may run at once

In cronjob mode every unit of work runs in its own ephemeral Job, and `dispatch.max_jobs_per_project`
bounds how many one project has in flight. A project record may set its own `max_jobs`. It
is a platform admin's field rather than an owner's, because a Job is cluster capacity every
project shares, and an owner raising it would take slots from the others. The project
settings page shows the value to owners with the `platform default` or `this project` badge,
renders the form for an admin alone, and the platform settings project list shows every
project's cap. `sodbreak project update <id> --set max_jobs=3` writes it, and
`--set max_jobs=null` clears it. The cluster wide `dispatch.max_jobs` still wins. See
[the dispatcher](dispatch.md).

## What a project spends

Every run a worker finishes adds its usage to one record per project per UTC day: a cycle,
a requested turn, an errand, a requested score, a rebase. The record carries the dollars the
providers priced, the input, output, and cached tokens, the request count, the wall clock
seconds, and how many runs of each kind landed. The engine keeps each run's own usage on its
own record, which answers "what did this cycle cost"; the day record answers "what did this
project cost in November" without reading every cycle of the month.

The day is UTC, because a bill wants one calendar everybody agrees on. The add is a
conditional write retried a few times, so two workers finishing runs for one project in the
same second lose nothing, and a write that still loses is logged and dropped rather than
failing a run that already delivered.

Spend is the platform's business, so a platform admin reads it and a project role does not.
The platform dashboard card and the platform settings project list both show the last thirty
days, and link to `/admin/projects/<id>/spend/`, which shows a window of 30, 90, or 365 days
as a bar chart and a table, and answers `?format=csv` with the same rows for a billing job.
`GET /api/v1/projects/<id>/spend?days=N` answers the rows as JSON, for an admin token.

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
