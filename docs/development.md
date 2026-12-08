# Development

## Set up a clone

```console
$ mise install
$ uv sync --all-groups
$ uv run pre-commit install
```

Or run `make setup`, which does all three.

`mise` supplies the OS tools. `uv` supplies the Python packages. One `mise.toml` serves a
local developer and the Dockerfile, so the two cannot drift.

| File | Load with | Supplies |
| --- | --- | --- |
| `mise.toml` | always | `uv`, Python 3.14, `gitleaks` |
| `mise.docs.toml` | `MISE_ENV=docs` | `java`, PlantUML, merman |
| `mise.deploy.toml` | `MISE_ENV=deploy` | `helm`, `kubectl`, `k3d`, `aws-cli`, `yq` |

## Three layers of local work

Local work is three things, and only the third needs a cluster. Knowing which layer you are
in saves a lot of waiting.

Tests need nothing
: `moto` mocks DynamoDB and S3 in process. `TestModel` replaces every model call. `make test`
  runs with no container, no cluster, and no credential. This is the layer to live in.

The web UI needs no cluster
: `sodbreak serve` is a Flask process. Point it at a seeded or mocked store and the dashboard
  renders.

The real topology needs the chart
: The worker, the sandbox pods, the ingress, and the service wiring only prove out in
  Kubernetes. There is no compose file, because the chart is the only stack definition and a
  compose file cannot model an Ingress, a ServiceAccount annotation, or a sandbox pod.

## Everyday commands

```console
$ make help        # list every target
$ make lint        # ruff check and ruff format --check
$ make format      # fix what ruff can fix
$ make test        # pytest with coverage, failing under 85 percent
$ make secrets     # gitleaks across the whole history
$ make docs        # sphinx-build -W, so a warning fails the build
$ make check       # everything CI runs
```

## Secrets

:::{danger}
Do not commit a secret. A secret that reaches git stays in the history after a later commit
removes it.
:::

Three layers guard this.

1. `.gitignore` lists `.envrc` and `.env`.
2. A `gitleaks` pre-commit hook scans every staged change, with rules in `.gitleaks.toml`.
3. `sodbreak` ignores a secret found in a TOML file, so a credential in
   `config/sodbreak.toml` has no effect.

Confirm the hook works rather than trusting it. Write a fake AWS key into a scratch file,
stage it, and check that the commit fails. Then delete the file.

## Tests

`pytest` runs the suite and `coverage` measures it. The floor is 85 percent, enforced by
`--cov-fail-under`.

| Tool | Covers |
| --- | --- |
| `moto` | DynamoDB and S3, with the `mock_aws` decorator |
| `time-machine` | lease timeouts and cycle timestamps |
| `respx` | Jira, GitHub, and Bitbucket HTTP calls |
| `TestModel` | a model call that returns a valid structured response |
| `FunctionModel` | a scripted ballot sequence, for the election and spread tests |

`TestModel` and `FunctionModel` ship with pydantic-ai. They are the most important test seam
in the project, and they cost no code.

:::{important}
`moto` patches the botocore event handlers, and boto3 snapshots those handlers when it builds
a client. So a client built before the mock starts bypasses the mock entirely.

Every storage class therefore builds its client lazily, inside a cached property, and never at
import time. This one rule makes the whole suite reliable.
:::

## Documentation

Pages use MyST flavored markdown. Docstrings use standard reStructuredText, so Napoleon stays
off in `docs/conf.py`.

Diagram sources live in `docs/diags/`. A page references the source file rather than inlining
the text, so one diagram has one home.

````markdown
```{mermaid} diags/architecture.mmd
```
````

Mermaid renders through merman, a Rust renderer that needs no browser and no Node.
`docs/_tools/mmdc.py` is a shim that supplies the `mmdc` compatible interface, because
`mermaid_cmd` holds one command path and merman installs no `mmdc` alias.

PlantUML renders through the jar that `mise.docs.toml` installs. A PlantUML class or component
diagram needs graphviz, which mise does not package. So the diagrams here are Mermaid plus
PlantUML sequence diagrams, and the build needs no graphviz. Install graphviz with `brew` or
`apt` before adding a class diagram.

Prose follows ASD-STE100. Keep sentences at or under 25 words. Use active voice. Reuse one
word per concept, and check the [glossary](concepts.md) before inventing a new one.

## Style

`ruff` lints and formats. The configuration lives in `pyproject.toml`, and a pre-commit hook
runs it.

Docstrings are required on a public module, class, and function. The convention is `pep257`
with reStructuredText field lists, not Google or NumPy style.
