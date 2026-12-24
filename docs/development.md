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
  renders. `make dev` does that against the memory backend, so the store starts empty and it
  empties again on exit. See [the web UI and the API](web.md).

The real stores need containers
: A cycle that survives a restart needs DynamoDB and S3 rather than the memory backend.
  `compose.yaml` runs DynamoDB Local, SeaweedFS, the web process, and the worker. `make stack-up`
  starts it. See [running locally](running-locally.md).

## Everyday commands

```console
$ make help        # list every target
$ make lint        # ruff check and ruff format --check
$ make format      # fix what ruff can fix
$ make test        # pytest with coverage, failing under 85 percent
$ make dev         # serve the dashboard and the API on port 8000, memory backend
$ make stack-up    # run the real stores and the worker in containers
$ make stack-down  # stop them, and keep the stored records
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

### Write the test key correctly

A badly shaped fake key passes the scan, and that reads as a broken hook. Two rules make the
test honest. Both come from the default `aws-access-token` rule.

1. **Use the base32 alphabet after the prefix.** The rule needs `AKIA` and then 16 characters
   from `A-Z` and `2-7`. A real key uses that alphabet. A key holding `0`, `1`, `8`, or `9`
   never matches, so it proves nothing.
2. **Keep the entropy above 3.** The rule carries an entropy floor. `AKIA` and 16 repeated
   characters scores 0, so it passes the scan. Use 16 random characters.

This command writes a key that satisfies both rules.

```console
$ python3 -c "import random,string
b32 = string.ascii_uppercase + '234567'
print('key_id = AKIA' + ''.join(random.choice(b32) for _ in range(16)))" > scratch_leak.txt
$ git add scratch_leak.txt
$ git commit -m "test: this commit must be blocked"
```

The hook rejects the commit. Then run `git reset HEAD scratch_leak.txt` and delete the file.

:::{note}
This page spells no key as a literal. The scanner reads this page too, and the allowlist no
longer exempts a bare key under `docs/`. `tests/test_gitleaks_config.py` joins its test key
from two pieces for the same reason. Copy that habit in a new fixture.
:::

### Two traps in the allowlist

`.gitleaks.toml` exempts a credential that names itself fake, such as `changeme` or
`not-a-real-key`. Two details control that, and both fail quietly.

**The regex matches the secret, not the line.** So `fake_key = <a real key>` stays a finding,
because the key itself carries no listed word. This is what keeps the word list narrow, and
`regexTarget = "line"` would remove it.

**No allowlist mixes a path rule with a regex rule.** Two conditions in one block need
`condition = "AND"`, because the gitleaks default is `"OR"`. Two things then go wrong.

1. gitleaks drops an unknown key with no warning. `matchCondition` is the plausible
   misspelling, and it leaves the block matching on the path alone. Every finding under that
   path disappears and the scan still reports success.
2. Version 8.30.1 honors `condition` in `gitleaks git` and in `gitleaks protect`, and it
   ignores the key in `gitleaks dir`. A mixed block is then strict in the pre-commit hook and
   loose in `make secrets`, which reports a clean tree for a file the hook blocks.

`tests/test_gitleaks_config.py` holds both rules. It reads the file, and it runs the binary in
both scan modes against a staged key. A disagreement between the two modes fails the suite.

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
