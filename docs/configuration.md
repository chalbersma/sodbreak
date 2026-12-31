# Configuration

## Three sources, in one order

Three sources supply a value.

1. A command line flag. This wins.
2. An environment variable. This beats the file.
3. A TOML file. This supplies the defaults.

So reading `config/sodbreak.toml` does not tell you what a process uses. Ask the process.

```console
$ sodbreak config show
$ sodbreak config show --format toml-keys | grep council
$ sodbreak config paths
```

The order lets the Helm chart set everything through a ConfigMap and a Secret. It also lets a
test override one field without a file.

An empty variable is a value, and it wins. `SODBREAK_JIRA_URL=""` beats a Jira site the file
sets, and the worker then refuses to start for a reason no file explains. So nothing that
forwards a name from a shell may forward it empty. `compose.yaml` uses the bare `NAME:` form,
which passes a variable through only when the shell sets it. The chart drops an empty value from
the ConfigMap and the Secret, so a blank key is absent rather than empty.
[Deploying](deploying.md) says how.

The third source is four files rather than one. Each one reads in turn, and a later file wins.

| File | git | Holds |
| --- | --- | --- |
| `config/sodbreak.toml` | tracked | The shipped defaults. No private value. |
| `sodbreak.toml` | tracked | A project override, at the repository root. |
| `config/sodbreak.local.toml` | ignored | Your private values. |
| `sodbreak.local.toml` | ignored | The same, at the repository root. |

The files merge key by key. A `[jira]` table in the last file replaces only the keys it names,
so the other keys keep the value an earlier file set. `sodbreak config paths` prints the list
and marks which files exist.

## Environment variable names

Every variable carries the `SODBREAK_` prefix. A nested key joins its parts with one
underscore.

| Setting | Variable |
| --- | --- |
| `project.maturity` | `SODBREAK_PROJECT_MATURITY` |
| `act.sandbox` | `SODBREAK_ACT_SANDBOX` |
| `storage.table_name` | `SODBREAK_STORAGE_TABLE_NAME` |
| `forge.base_url` | `SODBREAK_FORGE_BASE_URL` |
| `council.default.members` | `SODBREAK_COUNCIL__DEFAULT__MEMBERS` |

The last row is the exception, and the next section explains it.

`SODBREAK_CONFIG_FILE` replaces the file search. This gives the chart one variable to point
at a mounted ConfigMap.

### One underscore or two

pydantic-settings wants two underscores between the parts of a nested key. So
`SODBREAK_JIRA__URL` is the library spelling. That spelling is easy to mistype, and two real
variables teach the single underscore right beside it. `SODBREAK_JIRA_USER` and
`SODBREAK_WEB_SECRET_KEY` are both fields on `Settings` itself, so their one underscore is
part of the name rather than a separator.

So `sodbreak` accepts both forms. `UnderscoreEnvSettingsSource` reads the real field tree
and resolves `SODBREAK_FORGE_BASE_URL` to `forge.base_url`. It matches whole field names
rather than splitting on every underscore, which is why a field name holding an underscore
works. The double underscore form still works, and it wins when both are set.

One rule keeps needing the double underscore. Two tables are keyed by a name an operator
chose rather than by a field name. `council` is one and `providers` is the other. The key
sits in the middle of the path, and no field tree can predict it. So
`SODBREAK_COUNCIL__DEFAULT__MEMBERS` and `SODBREAK_PROVIDERS__VLLM__BASE_URL` each need the
double form.

:::{warning}
A misspelled name is still dropped in silence, because `extra="ignore"` is set. Run
`sodbreak config show` to read back what the process resolved.
:::

### A list takes JSON

A setting that holds a list reads its environment value as JSON. `worker.jira_backoff_seconds`
is one, and `council.default.model_mix` is another.

```bash
export SODBREAK_WORKER_JIRA_BACKOFF_SECONDS='[30, 30, 90, 200]'
export SODBREAK_WORKER_JIRA_BACKOFF_SECONDS='[]'
```

A comma separated value is not JSON, so `30,30,90,200` raises on startup rather than
resolving to one item or to nothing. That is the better of the two failures. A list that
quietly became a single string would change how long the worker waits for Jira, and nothing
would say so.

## Secrets

:::{warning}
Secrets never go in a TOML file. `sodbreak` drops a secret key when it finds one there, so a
credential written into `config/sodbreak.toml` has no effect. This is deliberate. A
configuration file belongs in git, and a credential does not.
:::

Store secrets in `.envrc`, which `direnv` loads and git ignores. Copy `.envrc.example`, which
names every variable and holds no value.

```console
$ cp .envrc.example .envrc
$ direnv allow
```

A `gitleaks` pre-commit hook scans every staged change. A pasted credential fails the commit
rather than reaching the history.

These ten fields read from the environment only.

| Field | Variable | Holds |
| --- | --- | --- |
| `jira_user` | `SODBREAK_JIRA_USER` | the Jira account |
| `jira_token` | `SODBREAK_JIRA_TOKEN` | its API token |
| `github_token` | `SODBREAK_GITHUB_TOKEN` | the GitHub token |
| `bitbucket_token` | `SODBREAK_BITBUCKET_TOKEN` | the Bitbucket token |
| `forge_deploy_key` | `SODBREAK_FORGE_DEPLOY_KEY` | an SSH private key for git alone. A project usually supplies it instead, see [forge access](projects.md#forge-access) |
| `forge_known_hosts` | `SODBREAK_FORGE_KNOWN_HOSTS` | `known_hosts` lines for a self hosted forge |
| `web_secret_key` | `SODBREAK_WEB_SECRET_KEY` | signs the session cookie and the CSRF token |
| `oidc_client_secret` | `SODBREAK_OIDC_CLIENT_SECRET` | completes the login code exchange |
| `api_token_key` | `SODBREAK_API_TOKEN_KEY` | signs the API tokens. Unset reuses the web secret key |
| `secrets_key` | `SODBREAK_SECRETS_KEY` | encrypts the per project secret store. Several, comma joined and newest first, rotate |

A project can hold the first four under its own names, and they then replace the global
value for that project alone. See [project secrets](projects.md#secrets).

Model provider keys carry no prefix, because pydantic-ai reads them itself. Set
`ANTHROPIC_API_KEY` or `FIREWORKS_API_KEY` as that library documents.

`sodbreak config show` masks every secret. A set secret renders as `**********` and an unset
one renders as `null`, so an operator can tell them apart without seeing either.

## Private values

A private value is not a credential, and it still must stay out of a public repository. The
Jira site names an employer. The project key and the epic name a board. The forge
coordinates name a repository. None of these is a secret, and all of them leak.

So seven keys stay empty in the tracked file.

| Key | Variable |
| --- | --- |
| `jira.url` | `SODBREAK_JIRA_URL` |
| `jira.project_key` | `SODBREAK_JIRA_PROJECT_KEY` |
| `jira.epic` | `SODBREAK_JIRA_EPIC` |
| `forge.base_url` | `SODBREAK_FORGE_BASE_URL` |
| `forge.org` | `SODBREAK_FORGE_ORG` |
| `forge.repo` | `SODBREAK_FORGE_REPO` |
| `forge.repo_url` | `SODBREAK_FORGE_REPO_URL` |

Set them in a file git ignores.

```console
$ cp config/sodbreak.local.toml.example config/sodbreak.local.toml
$ $EDITOR config/sodbreak.local.toml
```

A variable beats that file, so a deployment needs no file at all.

:::{note}
The settings denylist cannot cover these keys. `jira.url` is an ordinary string that the
application prints, renders, and sends to Jira. A secret field reads from the environment
only, and these fields have to read from a file too. So the guard is a test instead.
`tests/test_config.py` asserts that the tracked file holds no value for any key above, and
that git ignores every `local` path the loader reads.
:::

An empty `jira.url` stops the queue before any request. An empty `jira.epic` does the same,
because sodbreak can compose no query without it. Both messages name the file and the
variable that fix them.

### What to put in `jira.epic`

The epic is the whole gate on what the agent touches. `WorkQueue.refresh` writes every issue
the composed query matches into the store, and `next_item` claims the first one with no live
lease. Nothing filters a second time.

```toml
[jira]
project_key = "ABC"
epic = "ABC-12"
```

sodbreak composes one query from that pair.

```text
parent = "ABC-12" AND statusCategory != Done ORDER BY priority DESC, created ASC
```

So queueing an issue means moving it under the epic, and taking it back means moving it out.
A person needs no JQL at all.

Three parts carry a decision.

1. **`parent`** names the epic. One project owns one epic, so the epic bounds the blast
   radius the way a project key used to.
2. **`statusCategory != Done`** answers whether anyone still expects work on the issue. Every
   Jira project maps every status into one of three built-in categories. A person can rename
   a status and cannot rename a category. A `resolution IS EMPTY` test has a hole, because a
   workflow can close an issue without setting a resolution, and that issue then stays in the
   queue forever.
3. **`ORDER BY`** is the priority rule. The queue takes the first free match.

The epic must belong to `project_key`. A mismatched pair fails at startup, because it would
otherwise return an empty queue that reads like a quiet board.

Start with an epic that holds one issue. One issue proves the loop before the board does.

:::{admonition} `parent` is not universal JQL
:class: warning

A company-managed Jira Cloud project from before the issue hierarchy change, and many Data
Center versions, spell the epic as `"Epic Link"` or `cf[10014]`. On those boards the composed
query fails with `Field 'parent' does not exist`. Run `sodbreak worker --jql` with a hand
written query there.
:::

### The issues sodbreak files itself

A failing maturity target gets its own Jira issue, labelled `sbstandard:<target-id>`. That
issue then joins the same queue as any other, so the planner serves one source per cycle. See
[Jira](jira.md).

| Key | Default | What it does |
| --- | --- | --- |
| `jira.framework_type` | `""` | The issue type a framework issue takes, such as `Task`. |
| `jira.auto_file_framework` | `false` | Let the worker file one with no person asking. |
| `jira.max_framework_issues` | `3` | How many stay open in the epic at once, at most. |
| `jira.refile_after_days` | `180` | How long a closed one blocks a replacement. |

An empty `jira.framework_type` files nothing. An issue of the wrong type is worse than no
issue, because the board rejects it and the reason reaches nobody. Read
`sodbreak work groom --dry-run` before you set `auto_file_framework`.

`refile_after_days` of `0` stops the worker from refiling on its own at all. The button on the
target page always files, whatever the window says, so a person is informed rather than
blocked.

:::{admonition} A container only forwards the names `compose.yaml` lists
:class: warning

`SODBREAK_JIRA_AUTO_FILE_FRAMEWORK` resolves on the host and does nothing in a container
until the service's `environment` block names it. The worker then reads the mounted TOML file
instead, and the log says `0 filed` with no reason given. `tests/test_compose.py` enforces the
list for both services. Check the container itself before you doubt the setting.

```console
$ docker compose exec worker env | grep SODBREAK_JIRA_AUTO_FILE
```
:::

### The issues a planning run files

An issue labelled `sb:ticket` researches a topic and then files one Jira issue per decision.
Each child carries a `sbplan:<source-key>` label and a link back to its source. See
[Jira](jira.md#how-a-planning-run-files-its-children).

| Key | Default | What it does |
| --- | --- | --- |
| `jira.max_planning_issues` | `10` | How many issues one planning run may file, at most. |
| `jira.causes_link_type` | `Causes` | The Jira link type that joins a child to its source. |

`max_planning_issues` exists for the reason `max_framework_issues` exists. The prompt states
the ceiling, so a run normally stays under it. A run that asked for forty issues anyway files
the first ten and records a note saying the rest were dropped.

No link type name is universal. Jira ships `Problem/Incident` on some sites and `Causes` on
others, and an administrator renames either one. A refused link leaves the child issue filed,
so a wrong name here costs a link rather than the work.

### What to put in `jira.start_delay_seconds`

How long a new issue waits before a worker takes it. The default is `21600`, which is six
hours.

```toml
[jira]
start_delay_seconds = 21600
```

A person writes an issue, then keeps editing it. The acceptance criteria usually arrive last.
This wait keeps a cycle from planning against half an issue.

The clock runs from the time Jira created the issue, which Jira sets once and never moves. So
an edit does not extend the wait.

| Value | What happens |
| --- | --- |
| `21600` | A new issue waits six hours. This is the default. |
| `0` | Every issue is claimable at once. The feature is off. |
| `900` | A new issue waits fifteen minutes. |

A person starts one issue early from the web UI, from `POST /api/v1/work/<issue_key>/start`,
or from `sodbreak work start ABC-412`. That override sets a stored flag on one issue, and it
changes nothing for the next issue.

An issue with no recorded create time is claimable at once. See
{doc}`the start delay <loop>` for why this fails open rather than closed.

Note that `sodbreak cycle run --work-item ABC-412` never waits, whatever this setting reads.
It takes the issue straight from Jira and skips the queue.

### What to put in `jira.project_key`

Your Jira project key, which is the prefix on the issue keys. `ABC` for `ABC-412`.

:::{warning}
Nothing reads this value today. It reaches `JiraClient.project_key` and stops there. The JQL
query selects the work, so the query is the setting that matters. Set the key for the day it
gets a reader, or leave it blank. It changes no behavior either way.
:::

### What to put in `jira.cloud`

Leave it out. `looks_like_cloud` reads the host and decides.

| Value | What sodbreak sends |
| --- | --- |
| `true` | `SODBREAK_JIRA_USER` and `SODBREAK_JIRA_TOKEN`, as basic authentication. |
| `false` | `SODBREAK_JIRA_TOKEN`, as a bearer token. |
| absent | Whatever the host says. |

The guess checks four Atlassian domains: `atlassian.net`, `jira.com`, `jira-dev.com`, and
`atlassian.com`. It matches a whole label, so `atlassian.net.example.invalid` stays Data
Center.

Set the value when the guess is wrong. Atlassian Cloud also serves a site from a domain the
customer owns, and no host test can recognize one. A wrong guess sends the wrong scheme, and
Cloud answers a bearer token with `403 Failed to parse Connect Session Auth Token`. So every
401 and 403 from Jira carries one sentence that names the scheme sodbreak sent and this
setting.

```console
$ curl -s https://your-site.example.com/rest/api/2/serverInfo | grep deploymentType
```

That endpoint needs no credential, and `deploymentType` is the authoritative answer. The
client does not call it, because a probe would put one network round trip in front of every
command.

### Which Jira Cloud token to create

Cloud takes an API token from
[id.atlassian.com](https://id.atlassian.com/manage-profile/security/api-tokens). That page
creates two kinds, and only one of them works with sodbreak.

| Kind | Where it authenticates | Works with sodbreak |
| --- | --- | --- |
| Without scopes | the site host, such as `https://your-site.atlassian.net` | yes |
| With scopes | `https://api.atlassian.com/ex/jira/<cloudId>` only | no |

Create the token **without scopes**. `JiraClient` builds `atlassian.Jira` against the site
host, so a scoped token never reaches an endpoint that accepts it.

:::{warning}
A scoped token fails in near silence, and this is the worst failure in the Jira path.

Jira Cloud answers an unauthenticated caller on `/rest/api/3/search/jql` with
`200 {"issues":[],"isLast":true}` rather than with a 401. So a scoped token produces an empty
queue rather than an error. `sodbreak worker --once` then prints `stopped on idle`, reports
`1 polls, of which 1 claimed nothing`, and exits 0. Nothing in that output says the worker
reached Jira as nobody.

`raise_for_status` cannot catch this, because no status at or above 400 ever arrives.

One request tells them apart. `GET /rest/api/3/myself` needs authentication and no project
permission. It answers 200 for any authenticated account, and 401 for an unauthenticated one.

```console
$ curl -s -o /dev/null -w '%{http_code}\n' \
    -u "$SODBREAK_JIRA_USER:$SODBREAK_JIRA_TOKEN" \
    "$SODBREAK_JIRA_URL/rest/api/3/myself"
```

A `200` means the credential works. A `401` means Jira is treating sodbreak as anonymous, and
a scoped token is the first thing to check.
:::

Two details save time when a token looks right and still fails.

The token prefix identifies nothing. Both kinds start `ATATT`, and Atlassian states that it
varies the token length on purpose. So neither the prefix nor the length tells you whether a
token carries scopes. The token list at `id.atlassian.com` does: a scoped token offers a
**View scopes** action, and an unscoped token offers none.

A rejected credential and a missing permission look different on `/rest/api/3/myself`. A
credential that authenticates returns 200 there even when the account cannot browse a single
project. So a 401 means the credential, and a 200 with an empty search means the permission
or the query.

## The forge

### What to put in `forge.kind`

Two values work, and the spelling is lower case and exact.

| Value | Covers |
| --- | --- |
| `github` | github.com and GitHub Enterprise Server, through `forge.base_url`. |
| `bitbucket` | Bitbucket Cloud and Bitbucket Data Center, through `forge.base_url`. |

`bitbucket` is one value for two products on purpose. `BitbucketForge.cloud` reads
`forge.base_url` and picks the dialect. An empty base URL means Cloud, because Data Center
always has a host name of its own. The paths, the request body, and the response field names
differ between the two, and nothing else does.

:::{warning}
`forge.kind` is a plain string rather than an enum, so a typo loads without a complaint. The
failure arrives later, when `forge_for` raises `forge.kind is 'githib'. Known kinds:
bitbucket, github`. Run `sodbreak config show` to read back what the process resolved.

`.envrc.example` keeps the `SODBREAK_FORGE_KIND` line commented out for the same reason. The
field defaults to `github`, and an empty export beats a default, so a blank line there would
reach `forge_for` as `''`.
:::

### What to put in `forge.base_url` and `forge.org`

`forge.org` carries a different thing on each Bitbucket product. Two layers read it, and a
wrong value fails at the clone rather than at the API call.

| Setting | Bitbucket Cloud | Bitbucket Data Center |
| --- | --- | --- |
| `forge.base_url` | Leave it empty. | The site, such as `https://git.example.com`. |
| `forge.org` | The workspace id, from the URL. | The project key, normally upper case. |
| API root | `https://api.bitbucket.org` | `<base_url>/rest/api/1.0` |
| Clone URL | `https://bitbucket.org/<org>/<repo>.git` | `<base_url>/scm/<org>/<repo>.git` |

Cloud serves two host names. `api.bitbucket.org` serves the API, and `bitbucket.org` serves
git and the web site. So a Cloud `forge.base_url` is a site name rather than an API root, and
`BitbucketForge` ignores it. Either spelling means Cloud, and both reach the API root above.

Data Center serves git under `/scm/<project>/<repo>.git`. GitHub and Bitbucket Cloud both
serve it at the root. `repo_url_for` adds the prefix for Data Center alone.

:::{tip}
Set `forge.repo_url` to override the whole clone URL. An SSH URL and a local path both work,
and neither takes a credential helper. This is the escape hatch for a forge with a path
layout the table above does not cover.
:::

GitHub Enterprise Server needs one setting too. Set `forge.base_url` to the API root, which
is `https://<host>/api/v3`. That product serves git at the root instead, so `repo_url_for`
drops the `/api/v3` path again and clones `https://<host>/<org>/<repo>.git`.

### How to add a forge token

Both tokens are secrets, so both read from the environment only.

```bash
export SODBREAK_GITHUB_TOKEN=
export SODBREAK_BITBUCKET_TOKEN=
```

Put the value in `.envrc` and run `direnv allow`. Set the one that matches `forge.kind`.
That token is the platform default. A project owner narrows it to one repository, with a
repository scoped token or a deploy key, on the project settings page. See
[forge access](projects.md#forge-access).
`WorkspaceManager.from_settings` reads `bitbucket_token` when the kind is `bitbucket`, and
`github_token` otherwise. The `worker` service in `compose.yaml` forwards both names, so a
restart picks up a new value. The `web` service forwards neither, because the dashboard
opens no pull request.

The token needs rights to push a branch and to open a pull request. It must not need merge
rights. A human reviews and merges every pull request sodbreak opens.

Three kinds of Bitbucket credential exist, and two work.

| Credential | Works | Note |
| --- | --- | --- |
| Data Center HTTP access token | yes | Create it on the repository or the project. |
| Bitbucket Cloud API token | yes | Replaces the app password. |
| Bitbucket Cloud app password | no | It needs basic authentication, which this sends no path for. |

`BitbucketForge` sends `Authorization: Bearer <token>`, which is why an app password fails.
`possible_todo.md` records that gap.

:::{note}
A token reaches git a second way, and it needs no extra setting. `WorkspaceManager` clones
and pushes over HTTPS through a credential helper, which reads the token from the process
environment. The token never enters a URL, an argument, or `.git/config`.

The user name beside it comes from `forge.kind`. Bitbucket wants `x-token-auth` and GitHub
wants `x-access-token`, and Bitbucket Cloud refuses an access token under any other name. So
leave `forge.git_username` empty. Set it only for a forge sodbreak never heard of.
:::

## Authentication

```toml
[auth]
issuer = ""                 # the OIDC issuer URL. Empty turns login off
client_id = ""
scopes = ["openid", "email", "profile"]
admins = []                 # addresses that become platform admins on first login
session_hours = 12
token_max_days = 90         # the longest an API token lasts
dev_user = ""               # sign every page request in as this address, with no provider
```

`issuer` and `client_id` are private rather than secret, so they follow the Jira rule above.
`admins` is how the first admin exists on a fresh store, and `sodbreak user grant` is the
other way. `dev_user` is for a laptop and a test: it refuses to coexist with an issuer, and a
release that sets it must stay behind `make port-forward`.

`[auth.issuers]` names the external OIDC issuers whose tokens the API accepts, keyed by a
name you choose, so its environment form needs the double underscore.

```toml
[auth.issuers.github]
issuer = "https://token.actions.githubusercontent.com"
audience = "sodbreak"
required_claims = { repository_owner = "acme" }
user_id = "svc:github-actions"
```

See [authentication](auth.md).

## Models

One table holds every model name. Council code names a role and never a model, so one edit
swaps the whole mix. This is what makes a sweep cheap to run.

```toml
[models]
"councilor.fast" = "fireworks:llama-v3p3-70b-instruct"
"councilor.deep" = "fireworks:deepseek-v3"
"councilor.contrarian" = "anthropic:claude-sonnet-5"
"planner.deep" = "anthropic:claude-opus-5-5"
"actor" = "anthropic:claude-opus-5-5"
"repairer" = "anthropic:claude-sonnet-5"
"summarizer" = "fireworks:llama-v3p3-70b-instruct"
```

`repairer` and `summarizer` are the two optional roles. Remove either key and the work runs
on `actor`, so a deployment that never configured them still gets both features.

`repairer` runs the [repair pass](act.md#a-failed-check-gets-one-repair-pass), which fixes a
check the Act run broke. Point it at a different model when a cheaper or a more careful one
fixes a lint error better than the model that wrote the change.

`summarizer` writes one paragraph per delivered cycle, for [the weekly Jira
comment](jira.md#the-weekly-executive-summary). It reads what the cycle already wrote and it
runs no tool, so a small model suits it.

pydantic-ai resolves the prefix itself. `anthropic:` reaches Claude. `fireworks:` reaches
Fireworks AI. `litellm:` reaches a self hosted LiteLLM gateway over HTTP, and it needs no
Python package. A test uses `test`, which selects `TestModel` and makes no network call.

A variable overrides one role for one run. The name is `SODBREAK_MODELS__` plus the role, such
as `SODBREAK_MODELS__actor=test`. Five role names hold a dot, and bash refuses to export a
variable name with a dot in it. Use `env` for those.

```console
$ env 'SODBREAK_MODELS__councilor.fast=test' sodbreak llm roles
```

Read back what the process resolved with one command.

```console
$ make list-set-models
```

It prints the files the loader found, every role with the model and the backend it reaches,
and the credential state of each backend. It exits non-zero when a backend cannot start.
[The running locally page](running-locally.md) covers the container, which resolves its own
values.

## Providers

`sodbreak` ships five backends. Run `sodbreak llm list` to read them, along with the variable
behind each credential. The `[providers]` table reaches a sixth. It is optional, and it is
empty by default. [The settings page](web.md) shows the same table in a browser.

Two kinds exist, and `kind` picks between them.

### Declare a new backend

`kind = "openai-compatible"` declares a backend the code does not know. The entry key becomes
the model prefix, and `sodbreak` reaches the endpoint through `OpenAIProvider`. This covers a
self hosted vLLM, a vendor that serves the OpenAI API, and any other endpoint that speaks it.

```toml
[providers.vllm]
kind = "openai-compatible"
base_url = "http://vllm.internal:8000/v1"
model = "vllm:qwen3-coder-30b"
api_key_var = "VLLM_API_KEY"

[models]
"councilor.deep" = "vllm:qwen3-coder-30b"
```

Both `base_url` and `model` are required, and `model` has to start with the entry key. The
entry key is the prefix a role writes, so a mismatch would name a backend that does not exist.

The credential is optional. A self hosted server usually asks for none, and `sodbreak` then
reaches it with no key rather than with an empty one. The difference matters, because
`OpenAIProvider` builds with no credential and raises on an empty string.

### Adjust a backend that ships

`kind = "built-in"` is the default. The entry key has to name one of the five shipped
backends. Use this to point `ollama` at another host, or to read a credential from a variable
of your own naming.

```toml
[providers.ollama]
base_url = "http://gpu-box.internal:11434/v1"
api_key_var = "TEAM_OLLAMA_KEY"
```

An entry that would do nothing raises rather than passing in silence. A `base_url` on
`anthropic` or `bedrock` raises, because each reaches an address pydantic-ai owns. An
`api_key_var` on `anthropic`, `fireworks`, or `bedrock` raises too, because pydantic-ai reads
those variables itself under the name it chose. A rename would move the preflight and leave
the run where it was. A `credentials` on anything but `bedrock` raises, because no other
backend reads it.

### Bedrock is off until named

`bedrock` has two ways in, and a deployment that has neither has none. A bearer token in
`AWS_BEARER_TOKEN_BEDROCK` is one. The other is an explicit opt-in to the boto3 credential
chain, which is how `AWS_PROFILE` and EKS Pod Identity reach it.

```toml
[providers.bedrock]
credentials = "chain"
```

`SODBREAK_PROVIDERS__BEDROCK__CREDENTIALS=chain` says the same thing from the environment. With neither
set, `sodbreak llm check` reports Bedrock as unset, a role on a `bedrock:` model fails the
preflight, and the settings page reads it as off. The opt-in exists because the local stack
exports throwaway AWS keys for its own DynamoDB, and the chain would otherwise pick those
up, report Bedrock as reachable, and fail on the first call.

### The Fireworks endpoint

`fireworks` does take a `base_url`, and one kind of account needs it. Fireworks serves
inference from more than one region. An account with data residency answers only on its own
regional host, and the default host refuses it.

```toml
[providers.fireworks]
base_url = "https://us.api.fireworks.ai/inference/v1"
```

`FIREWORKS_BASE_URL` sets the same value, and the variable beats the file.

:::{warning}
This failure does not read like an endpoint problem. Every member of every council fails at
once, and the body names the region rather than the key.

```text
status_code: 403, body: {'message': 'region not allowed: your account has US data
residency, so send requests to https://us.api.fireworks.ai instead.'}
```

The key is valid, the model exists, and `make list-set-models` reports `ready`. So the
preflight cannot catch this. It reads no endpoint and makes no call. Take the host out of the
message body, add `/inference/v1`, and set it.
:::

The stack reads this variable in the worker container. `compose.yaml` names it in the worker
`environment:` block, next to `FIREWORKS_API_KEY`. So a shell that exports it reaches the
worker. Restart the stack after you set it, because a running container keeps the environment
it started with. Run `make legacy-stack-up` again to pick the new value up.

### Two limits worth knowing

A configured backend carries no command line flag. A parser is built before any configuration
file is read, so the flag cannot exist. Reach the backend through the `[models]` table, and
override the endpoint with the environment variable `sodbreak llm list` prints.

A built client reports its system as `openai`. So a cost report may price a self hosted model
at the OpenAI rate.

:::{warning}
No credential goes in this table. `api_key_var` names the variable that holds the key, and it
never holds the key. The TOML secret filter covers the five fields on `Settings` itself, and
a nested table is out of its reach. A key written here would reach the process, and then a
committed file would carry a credential.
:::

## Council shape

The shape is the thing the experiment varies, so every part of it is configuration.

```toml
[council.default]
members = 5
rounds = 2
election = "plurality"
aggregator = "median"
control_member = true
cache_verdicts = true
model_mix = ["councilor.fast", "councilor.fast", "councilor.deep",
             "councilor.deep", "councilor.contrarian"]
```

The model mix cycles when it is shorter than `members`. A sweep can therefore vary the
member count without rewriting the mix for every step of the grid.

## Promotion

Promotion is a quorum with hysteresis, not a unanimity rule. A unanimity rule lets one hard
target freeze the project at its current maturity forever.

```toml
[project]
pass_level = 4              # the rubric level that counts as a pass
promote_quorum = 0.9        # share of active targets that must pass
promote_cycles = 2          # consecutive cycles meeting the quorum
promote_blocking_fail = 0   # targets in FAIL that block whatever the quorum says
promote_confirm = true      # a human approves the promotion
demote_cycles = 3           # consecutive cycles below quorum raises a proposal
```

A quorum of 0.9 lets one hard target lag without freezing the project.
`promote_blocking_fail = 0` still stops a promotion while any target sits in outright `FAIL`,
so the quorum cannot hide a real problem. An exempt target counts as passing, which is what
the exempt state is for.

Demotion is a proposal too, never automatic.

## Budget

A cycle shares one token ceiling and one dollar ceiling. Each agent run gets its own
ceilings on top of those.

```toml
[budget]
max_cycle_tokens = 6000000   # the whole cycle, across every stage
max_cycle_usd = 25.0         # the whole cycle, across every stage
max_act_runs = 3             # how many times Act may retry
turn_tokens = 2000000        # one Act turn a person asked for
act_request_limit = 200      # one Act run, model requests
act_tool_calls_limit = 400   # one Act run, tool calls
act_run_usd = 5.0            # one Act run, dollars
repair_run_usd = 1.0         # one repair pass, dollars. 0.0 turns the pass off
repair_request_limit = 40    # one repair pass, model requests
repair_tool_calls_limit = 60 # one repair pass, tool calls
rebase_run_usd = 2.0         # one conflict round of a rebase, dollars. 0.0 abandons a conflict
rebase_request_limit = 40    # one conflict round, model requests
rebase_tool_calls_limit = 80 # one conflict round, tool calls
summary_run_usd = 0.25       # one day's summary paragraph, dollars. 0.0 turns the call off
summary_request_limit = 4    # one day's summary paragraph, model requests
```

`max_cycle_tokens` is the value to watch. Act reads files and runs commands, and every
result stays in the message history for every later request. So the token count grows with
the square of the work rather than with the work. One observed run spent 1.95 million tokens
across 33 requests, which is about 59,000 input tokens per request, and it stopped with two
plan steps of five finished.

The cycle ceiling and the run ceilings do not overlap. `CycleBudget.act_limits` passes the
smaller of the per run ceiling and what the cycle has left. So Plan and Improve consumption
shrinks the ceiling Act gets. See [the budget section](loop.md#the-budget-in-two-layers) for
how a stage records what it was allowed, and how a retry raises it for one cycle.

`turn_tokens` is the one ceiling a person's turn reads instead of `max_cycle_tokens`. A cycle
that used its whole token ceiling would otherwise refuse every turn, so a run that stopped
mid plan could never be told to continue. Nothing starts a turn except a person, so this
ceiling bounds one deliberate ask rather than an unattended loop. See [a turn gets its own
token allowance](act.md#a-turn-gets-its-own-token-allowance).

### The repair pass

The three `repair_*` values bound the [repair
pass](act.md#a-failed-check-gets-one-repair-pass), which runs after an Act run fails the
repository's checks. They sit apart from the `act_*` values because the task is different.
The repair agent reads a short prompt and fixes one check. The Act agent reads a repository
and runs a plan. So the defaults are much smaller.

These read no cycle remainder, which is deliberate. Every token limited Act run ends
unverified, because the final request answers with no tools and no check can run after it. So
the cycle that most wants a repair pass is the one with nothing left, and a remainder would
refuse it. The pass stays bounded three ways instead. `repair_run_usd` caps the dollars, the
two limits cap the requests and the tool calls, and the pass runs once per Act run.

`repair_run_usd = 0.0` turns the pass off. That is why this one field accepts zero where
`act_run_usd` does not. A non-positive `act_run_usd` is a stopped cycle rather than a cheap
run, so the loader refuses it.

### The rebase

The three `rebase_*` values bound one conflict resolving round of a [rebase
ask](asks.md#the-rebase). A rebase that conflicts on several commits runs one round per
commit, each under these ceilings again, and `MAX_ROUNDS` bounds the count. They read no
cycle remainder, for the reason the repair values do not. `rebase_run_usd = 0.0` lets a clean
rebase through and abandons one that conflicts rather than asking a model. The round runs as
the `rebaser` role, or as `actor` when the table holds no such key.

A project overlays any of these through its budget tab, so one project can run its rebases
cheaper than the rest.

## The weekly summary

A delivered cycle adds itself to one comment per ISO week on its Jira issue, and so does
every commit on every branch of the issue. Five settings bound it, and
[the Jira page](jira.md#the-weekly-executive-summary) says what it writes.

```toml
[jira]
comment_summary = true
summary_timezone = "America/Los_Angeles"
summary_sweep_seconds = 900

[budget]
summary_run_usd = 0.25
summary_request_limit = 4
```

`comment_summary = false` is the off switch for the whole feature. Nothing is stored and
nothing is posted.

`summary_timezone` names the zone that groups the days inside one comment, and that picks
the ISO week a cycle lands in. **This is the only display zone in the project.** Every stored
time is UTC and stays UTC. A cycle that finishes at 18:30 Pacific is already the next day in
UTC, so a UTC heading would file half a week's work under the wrong date. Any IANA name
works, such as `UTC`, `Europe/Berlin`, or `Asia/Kolkata`. A name this system cannot resolve
fails at startup rather than on the first finished cycle.

`summary_sweep_seconds` is how often the groom asks origin whether anyone pushed to an
issue's branches and closes yesterday's paragraphs. One sweep is one `ls-remote` for the whole
repository and a log for each issue whose branches moved, so the default of fifteen minutes
costs little. `0` sweeps on every groom, which in deployment mode is every idle poll. In
cronjob mode the groom Job runs the sweep once, so the CronJob schedule bounds it as well.

The two `[budget]` values bound one day's paragraph. They are the smallest ceilings in the
project, because the summarizer reads a short prompt, runs no tool, and answers with under 80
words. A paragraph is written when the day's rows change and once more when the day closes,
so a working day costs a handful of calls. No tool call limit appears here, because a model
with no tools cannot run away through one.

`summary_run_usd = 0.0` turns the model call off. The comment still goes out, with the rows and
no paragraph. That matches `repair_run_usd`, and for the same reason. The feature degrades
rather than stopping.

## The dispatcher

`[dispatch]` configures the CronJob shape of the worker, where every unit of work runs in its
own Kubernetes Job. See [the dispatcher](dispatch.md). Nothing here is read in deployment
mode.

| Setting | Default | What it does |
| --- | --- | --- |
| `namespace` | `""` | Where the Jobs run. Empty reads the pod's own namespace. |
| `max_jobs` | `4` | Jobs in flight across every project. |
| `max_jobs_per_project` | `2` | Jobs in flight for one project, unless its record sets `max_jobs`. |
| `job_deadline_seconds` | `7200` | `activeDeadlineSeconds` on every Job. Keep it above `jira.lease_seconds`. |
| `keep_finished_seconds` | `3600` | `ttlSecondsAfterFinished` on every Job, and when the dispatcher reaps one. |
| `schedule_seconds` | `300` | What the CronJob schedule means in seconds, for the dispatcher heartbeat. |
| `job_template` | `""` | The Job pod shape as JSON. The Helm chart renders it. |
| `scrub_environment` | `true` | An ephemeral worker drops the platform credentials from its environment. |

The chart writes every one of these into the ConfigMap in cronjob mode, so a values file is
where they change. `job_template` is a JSON object with `image`, `imagePullPolicy`,
`serviceAccountName`, `envFrom`, `resources`, `securityContext`, `podSecurityContext`,
`nodeSelector`, `tolerations`, `affinity`, and `varPath`, and the dispatcher fills the
arguments, the labels, and the name.

## AWS endpoints

The code never passes `endpoint_url` to boto3. Two environment variables do the whole local
and cloud switch instead.

```bash
AWS_ENDPOINT_URL_DYNAMODB=http://dynamodb:8000
AWS_ENDPOINT_URL_S3=http://seaweedfs:8333
```

The local path sets both. The cloud path sets neither, and boto3 reaches real AWS. So the
application code is identical in both places.
