# Command line tools

One console script holds every command.

```{argparse}
:module: sodbreak.cli.main
:func: get_argparse
:prog: sodbreak
```

## How the help output stays readable

Every CLI module exposes one function with this shape.

```python
def get_argparse(color: bool = False, prog: str = "sodbreak-council") -> argparse.ArgumentParser:
    """Build the parser for the council command.

    :param color: Color the help output. sphinx-argparse relies on the ``False`` default.
    :param prog: The program name that the help output shows.
    :returns: The configured parser.
    """
    parser = argparse.ArgumentParser(prog=prog, description="...", color=color)
    parser.add_argument(...)
    return parser


def main() -> int:
    parser = get_argparse(color=True)
    ...
```

Two callers use the function, and they want different output.

1. `sphinx-argparse` calls it with the defaults. `color=False` then keeps this page readable,
   because an ANSI escape sequence in a help string renders as noise.
2. `main` calls it with `color=True`. A person who runs `--help` in a terminal gets a colored
   message.

The `color` keyword arrived in `argparse` in Python 3.14, which is why 3.14 is the floor for
this project rather than a preference.

## Adding a command

Two edits, in two files.

1. Write a module beside `src/sodbreak/cli/main.py`. Give it `add_arguments(parser)` and
   `get_argparse(color=False, prog=...)`.
2. Add one `Subcommand` entry to `SUBCOMMANDS` in `sodbreak.cli.main`.

The dispatcher imports a subcommand module only when the parser builds, and it builds every
subparser from `add_arguments`. So the arguments stay defined once and `sphinx-argparse` can
read each command on its own.

A new command also joins `ARGPARSE_MODULES` in `tests/test_cli.py`. That list drives the
parametrized contract test, so a command that breaks the `color=False` default fails the test
suite rather than `make docs`.

## sodbreak config

```{argparse}
:module: sodbreak.cli.config_cmd
:func: get_argparse
:prog: sodbreak config
```

## sodbreak targets

`validate` belongs in CI. It reports every bad file in one run, and it exits 2 when it finds
one. See [targets](targets.md) for the file format and the maturity ladder.

```{argparse}
:module: sodbreak.cli.targets_cmd
:func: get_argparse
:prog: sodbreak targets
```

## sodbreak llm

`check` reports whether a run can start. It makes no network call, and it prints no
credential value. Run it before a sweep, because a sweep that finds an unset key on case 19
of 25 has already spent the money on the first 18.

`list` prints every backend and the variable behind each credential. `roles` prints the
configured role table and the provider each role reaches.

One backend needs this more than the others. `LiteLLMProvider` reads no environment variable,
and its base URL defaults to the OpenAI API. So a `litellm:` role with no gateway URL does
not fail. It sends the evidence pack to OpenAI instead. `check` refuses that run.

```{argparse}
:module: sodbreak.cli.llm_cmd
:func: get_argparse
:prog: sodbreak llm
```

## sodbreak council

`run` scores one target. `sweep` compares a grid of shapes against the labeled golden set.
Pass `--models test` for a run that needs no key and opens no socket. See
[councils](councils.md) for the protocol and [the council experiment](experiment.md) for the
sweep columns.

```{argparse}
:module: sodbreak.cli.council_cmd
:func: get_argparse
:prog: sodbreak council
```

## sodbreak cycle

`run` runs one cycle, or resumes one that did not finish. `show` prints a stored cycle and
its stage records. `report` renders the verdicts of one cycle as a table, as JSON, or as a
SARIF 2.1.0 document. See [the cycle loop](loop.md) for the stages and the records.

`say` runs one more Act turn on a stored cycle, from what `--message` tells it. The turn
continues the conversation the last Act run saved, so the agent reads its own earlier work.
It runs in process, which suits an operator at a terminal. `say` always reads the configured
stores, because only those hold the saved conversation. It refuses a cycle the store does not
hold, and it refuses `--executor none`. See [a person can re-open a
run](act.md#a-person-can-re-open-a-run).

`ask` queues the same record the cycle page's form writes and leaves the run to the worker.
`--kind` picks what to ask for: another `turn`, a `pr` that finishes the work and delivers a
pull request, a `report`, Jira `tickets`, an `ops` errand over the cycle's issue, or a
`rebase` onto the default branch. Only the worker can run an errand or a rebase, because it
holds the Jira client and the mirror, so `ask` prints the ask id and the cycle page shows what
came of it.

Three flags make a first run safe. `--models test` needs no key and opens no socket.
`--dry-run` pushes nothing and opens no pull request. `--no-git` reads `--root` in place and
commits nothing. `--strict` on a report returns exit code 3 when a target blocks, which
suits a CI job.

```{argparse}
:module: sodbreak.cli.cycle_cmd
:func: get_argparse
:prog: sodbreak cycle
```

## sodbreak project

A project is a record in the store, and this command is the terminal side of the project
settings page. `list` and `show` read. `create ID` and `update ID` write, with `--name` and
any number of `--set path=value` flags. The path is dotted, so `jira.url`, `forge.repo`,
`rules.maturity`, and `budget.max_cycle_usd` all work. The value is read as JSON when it
parses and as text when it does not, so a URL needs no quoting and `3` is an integer.

```console
$ sodbreak project create payments --name "Payments" \
    --set jira.url=https://example.atlassian.net --set jira.project_key=PAY \
    --set jira.epic=PAY-1 --set forge.org=acme --set forge.repo=payments
$ sodbreak project grant payments alice@example.com owner
$ sodbreak project model-set payments actor anthropic:claude-sonnet-4-5
$ sodbreak project target-set payments ./my-target.md
$ sodbreak project forge-access payments   # which credential reaches the repository
$ sodbreak project forge-check payments    # prove it does, exit 3 when it does not
```

`forge-access` prints how the project reaches its repository: the transport, the clone URL,
what git authenticates with, what the API authenticates with, and whether each came from
the project or the platform. `forge-check` runs the same two probes the settings page's
Check access button runs. A repository scoped token or a deploy key is set with
`sodbreak secret set GITHUB_TOKEN`, `BITBUCKET_TOKEN`, or `FORGE_DEPLOY_KEY`, see
[forge access](projects.md#forge-access).

`seed` writes the first project from the TOML file when the store holds none. The web
process and the worker both do this at startup, so an operator rarely runs it by hand. See
[projects](projects.md) for the record, the roles, and the overrides.

```{argparse}
:module: sodbreak.cli.project_cmd
:func: get_argparse
:prog: sodbreak project
```

## sodbreak dispatch

One run of the dispatcher: refresh every enabled project's queue, list what is outstanding,
and start one ephemeral worker Job per unit, bounded by the caps in `[dispatch]`. A CronJob
runs it every few minutes in the chart's `cronjob` mode. `--dry-run` reaches no cluster and
prints the Jobs a run would start. See [the dispatcher](dispatch.md).

```console
$ sodbreak dispatch --dry-run
$ sodbreak dispatch --max-jobs 2 --namespace sodbreak
```

The Jobs the dispatcher starts run `sodbreak worker` with one of the unit flags, which also
run from a terminal against the real stores:

```console
$ sodbreak worker --project payments --ephemeral --issue PAY-412
$ sodbreak worker --project payments --ask 32dc1982
$ sodbreak worker --project payments --score ALL
$ sodbreak worker --project payments --groom
```

```{argparse}
:module: sodbreak.cli.dispatch_cmd
:func: get_argparse
:prog: sodbreak dispatch
```

## sodbreak secret

A project secret is a value the project's runs need and nobody should read back. `set NAME`
reads the value from standard input, from the environment variable `--from-env` names, or
from a prompt at a terminal. It never takes the value as an argument, because an argument
lands in the shell history. `list` prints names, kinds, and write times and never a value.

```console
$ printf '%s' "$JIRA_TOKEN" | sodbreak secret set JIRA_TOKEN --project payments --kind credential
$ sodbreak secret set OPENAI_API_KEY --project payments --from-env OPENAI_API_KEY --expose-to-sandbox
$ sodbreak secret set DASHBOARD_KEY --project payments --from-env DASHBOARD_KEY \
    --expose-to-sandbox --use ops          # ops errands alone, never an Act cycle
$ sodbreak secret list --project payments
```

The project comes from the global `--project` flag, or from the catalog when it holds exactly
one enabled project. `rotate-key` re-encrypts every secret with the first key in
`SODBREAK_SECRETS_KEY`, so an operator who put a new key at the front can then drop the old
one. See [project secrets](projects.md#secrets).

```{argparse}
:module: sodbreak.cli.secret_cmd
:func: get_argparse
:prog: sodbreak secret
```

## sodbreak serve

The command serves the dashboard and the JSON API from one process. It runs the Werkzeug
development server, which serves one developer well and a cluster badly. A container runs
`gunicorn sodbreak.web.wsgi:application` instead.

The default host is `127.0.0.1`, so the port refuses a connection from another host. Pass
`--host 0.0.0.0` to open it. Pass `--check` to build the application, print every route as
JSON, and exit. A deployment runs that as a readiness check, because a blueprint that fails
to register then shows up before a pod serves traffic. See [the web UI and the API](web.md).

```{argparse}
:module: sodbreak.cli.serve_cmd
:func: get_argparse
:prog: sodbreak serve
```

## sodbreak storage

Both actions repeat safely, so a deployment hook runs `init` on every upgrade. See
[storage](storage.md) for the key design and the local endpoint variables.

```{argparse}
:module: sodbreak.cli.storage_cmd
:func: get_argparse
:prog: sodbreak storage
```

## sodbreak user

Identity comes from the OIDC provider, so this command creates no password. It manages the
platform side of an account. `grant USER admin` is the one action a fresh deployment needs,
because nobody is an admin until `auth.admins` names them or an operator runs this. It works
before the person's first login. `disable` refuses every login and token of one account.
`reset-subject` forgets the provider subject pinned at first login, for a person whose
account the provider recreated.

`token USER --name NAME` mints an API token and prints it once. The store holds the token's
id, name, and expiry and never the value. `tokens USER` lists them and `revoke-token USER JTI`
revokes one. See [authentication](auth.md).

```{argparse}
:module: sodbreak.cli.user_cmd
:func: get_argparse
:prog: sodbreak user
```

## sodbreak work

Read the work queue, and start one held issue early. A new issue waits
`jira.start_delay_seconds` after Jira created it, because a person often keeps editing an
issue after writing it. `list` and `show` print that wait, so a person reads why nothing is
running before reaching for the override.

`start` drops the wait on one issue. It sets one stored flag and nothing else. It runs no
cycle, and the worker claims the issue on its next poll. The flag never clears, which makes a
repeated call safe.

`reject KEY --cycle ID --note TEXT` sends a delivered issue back to the queue. The cycle has
to be the issue's latest and both have to read done. The branch resets onto the default
branch, the next push forces with a lease, and the note reaches the planning council and the
Act agent of the next cycle. sodbreak closes no pull request. The forced push replaces its
content.

`groom` runs the pass that files the issues the maturity framework asks for. It is the same
pass the worker runs on an idle poll, from a terminal. `--dry-run` prints what a real pass
would file and writes nothing, so it needs no Jira credential at all. `--library DIR` reads
the target library from somewhere other than the configured root.

```console
$ sodbreak work groom --dry-run
$ sodbreak work groom --format json
```

`groom` exits 2 when the target library is unreadable, when the Jira credential is absent, or
when at least one create failed. A drafted target is not a failure. It waits on a person, and
the output says where to read it. See
[how a framework issue gets filed](jira.md#how-a-framework-issue-gets-filed).

Note that `sodbreak cycle run --work-item ABC-412` never waits. It reads the issue straight
from Jira and takes no lease, so the delay does not reach it. See
[the cycle loop](loop.md) for the clock and the fail open rule.

```{argparse}
:module: sodbreak.cli.work_cmd
:func: get_argparse
:prog: sodbreak work
```

## sodbreak worker

The worker polls the Jira queue of every enabled project and runs one cycle per claimed
issue. One process serves every project: it reads the project catalog, builds one project
worker per project from that project's own settings, and polls them round robin. It re-reads
the catalog every `worker.catalog_refresh_polls` polls, so a project an owner enabled from a
page is picked up without a restart. The global `--project` flag pins it to one project.

It needs a Jira site, so it refuses rather than polling nothing when no enabled project names
one. Run one cycle by hand with `sodbreak cycle run` instead.

Bound a first run. `--once` stops on the first empty poll. `--max-cycles` and `--max-polls`
set a ceiling, and the configured `worker.max_cycles` applies without the flag. The worker
refuses an approval request rather than deferring it, because nobody watches an unattended
run. A failed cycle returns exit code 3. See [the cycle loop](loop.md) for the lease and the
heartbeat.

```{argparse}
:module: sodbreak.cli.worker_cmd
:func: get_argparse
:prog: sodbreak worker
```
