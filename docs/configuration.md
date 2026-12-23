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

One setting keeps needing the double underscore. `council` is a table keyed by a council
name, so `SODBREAK_COUNCIL__DEFAULT__MEMBERS` holds data in the middle of the path and no
field tree can predict it.

:::{warning}
A misspelled name is still dropped in silence, because `extra="ignore"` is set. Run
`sodbreak config show` to read back what the process resolved.
:::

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

These five fields read from the environment only.

| Field | Variable |
| --- | --- |
| `jira_user` | `SODBREAK_JIRA_USER` |
| `jira_token` | `SODBREAK_JIRA_TOKEN` |
| `github_token` | `SODBREAK_GITHUB_TOKEN` |
| `bitbucket_token` | `SODBREAK_BITBUCKET_TOKEN` |
| `web_secret_key` | `SODBREAK_WEB_SECRET_KEY` |

Model provider keys carry no prefix, because pydantic-ai reads them itself. Set
`ANTHROPIC_API_KEY` or `FIREWORKS_API_KEY` as that library documents.

`sodbreak config show` masks every secret. A set secret renders as `**********` and an unset
one renders as `null`, so an operator can tell them apart without seeing either.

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
```

pydantic-ai resolves the prefix itself. `anthropic:` reaches Claude. `fireworks:` reaches
Fireworks AI. `litellm:` reaches a self hosted LiteLLM gateway over HTTP, and it needs no
Python package. A test uses `test`, which selects `TestModel` and makes no network call.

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

## AWS endpoints

The code never passes `endpoint_url` to boto3. Two environment variables do the whole local
and cloud switch instead.

```bash
AWS_ENDPOINT_URL_DYNAMODB=http://dynamodb:8000
AWS_ENDPOINT_URL_S3=http://seaweedfs:8333
```

The local path sets both. The cloud path sets neither, and boto3 reaches real AWS. So the
application code is identical in both places.
