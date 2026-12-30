# Development

## Set up a clone

```console
$ mise install
$ uv sync --all-groups
$ uv run pre-commit install
```

Or run `make setup`, which does all three.

`mise` supplies the OS tools. `uv` supplies the Python packages. One `mise.toml` serves a
local developer and every Docker image, so the two cannot drift.

| File | Load with | Supplies |
| --- | --- | --- |
| `mise.toml` | always | `uv`, Python 3.14, `gitleaks`, merman |
| `mise.sandbox.toml` | `MISE_ENV=sandbox` | `ripgrep` and every linter, for the Act sandbox image |
| `mise.docs.toml` | `MISE_ENV=docs` | `java`, PlantUML |
| `mise.deploy.toml` | `MISE_ENV=deploy` | `helm`, `kubectl`, `k3d`, `aws-cli`, `yq` |

`make tools-deploy` installs the last one. `make helm-lint`, `make cluster-up`,
`make image-load` and `make deploy-local` need it, and each one runs its tool through
`mise exec` with that environment selected. A bare `helm` on your path is a version nobody
pinned. See [Deploying](deploying.md).

Each overlay extends `mise.toml` rather than replacing it. `MISE_ENV=sandbox mise install`
installs python, uv, gitleaks, ripgrep, and the linters together. The Act stage checks its
own work by running a `make` target inside the sandbox, so every linter that a target may
run has to exist in that image.

### Every image reads these files too

`docker/Dockerfile` has one `tools` stage, which runs `mise install` against `mise.toml`.
The `web`, `worker`, and `sandbox` targets all build on that stage. So `python --version`
answers the same on your machine and in a container, and a version bump is one edit in one
file. The `sandbox` target loads `mise.sandbox.toml` on top, which is where its `ripgrep` and
its linters come from. See [the Act stage](act.md) for what that image is.

The images use no mise shim. A shim resolves its version from the config file it finds by
walking up from the current directory, and two of these images run somewhere else. The
worker runs with `working_dir: ${PWD}`, and the sandbox runs in `/work`, which holds
somebody else's repository. So the `tools` stage symlinks each real binary into `/opt/bin`
and keeps the shims off `PATH`. mise still owns the version. It owns it at build time
rather than at run time.

### The lock files

The pins in `mise.toml` are loose on purpose. `python = "3.14"` is a floor, and mise
resolves it to whatever patch is newest at install time. So a container built today and a
laptop set up last month would differ by a patch.

`[settings] lockfile = true` closes that. mise records the exact version and checksum of
every tool in a lock file beside each config, and the Dockerfile copies `mise.lock` into the
image. Regenerate every lock file after you change a version, and commit the result.

```console
$ make tools-lock
```

| Config | Lock file |
| --- | --- |
| `mise.toml` | `mise.lock` |
| `mise.sandbox.toml` | `mise.sandbox.lock`, plus `.mise/locks/` |
| `mise.docs.toml` | `mise.docs.lock` |
| `mise.deploy.toml` | `mise.deploy.lock` |

`.mise/locks/` needs a note, because it looks like scratch state and is not. Two sandbox
linters come from the `pypi:` backend, which resolves a dependency tree rather than one
release asset. mise writes a uv lock file per tool under `.mise/locks/mise.sandbox/`, and it
then refuses to install without one. The message reads `dependency sidecar ... No such file
or directory`. So the directory is committed, and `docker/Dockerfile` copies it into the
sandbox stage. Commit whatever `make tools-lock` writes there.

### The browser assets have their own pin

mise pins the OS tools. It does not pin htmx, because htmx has no mise registry entry, and
the npm backend would put a node runtime in every image that serves a page. So one small file
does the same job for the browser.

`web-assets.toml` names the version, the release URL, the destination, and both digests.
`src/sodbreak/web/static/htmx.min.js` holds the bytes, and it is committed. So a fresh clone
needs no network and no build step.

```console
$ make vendor-htmx    # fetch the pinned build and verify its digest
$ make vendor-check   # hash the committed file and report whether it matches
```

`tests/test_web_assets.py` hashes the committed file on every `make test`, which is what
makes the pin real. The whitespace hooks skip the path, because a hook that appended one
newline would change the digest. See [the web UI and the API](web.md) for the rest.

`min_version` in `mise.toml` pins mise itself, because mise is the installer rather than an
installed tool. The Dockerfile names the matching image tag, and `tests/test_compose.py`
asserts the two agree. A local mise older than `min_version` refuses to read the file, which
is loud and correct. An older mise may resolve a different version of something.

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
  `compose.yaml` runs DynamoDB Local, SeaweedFS, the web process, and the worker.
  `make legacy-stack-up` starts it. See [running locally](running-locally.md).

## Everyday commands

```console
$ make help        # list every target
$ make lint                # ruff check and ruff format --check
$ make format              # fix what ruff can fix
$ make test                # pytest with coverage, failing under 85 percent
$ make dev                 # serve the dashboard and the API on port 8000, memory backend
$ make legacy-stack-up     # run the real stores and the worker in containers
$ make legacy-stack-down   # stop them, and keep the stored records
$ make secrets             # gitleaks across the history and the working tree
$ make docs                # sphinx-build -W, so a warning fails the build
$ make check               # everything CI runs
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

### Two config files, and why

`make secrets` runs two passes and they read two files.

| Pass | Config | Reads |
| --- | --- | --- |
| `gitleaks git` | `.gitleaks.toml` | every commit in the history |
| `gitleaks dir` | `.gitleaks.dir.toml` | every file on disk, tracked or not |

The pre-commit hook reads `.gitleaks.toml` as well. So two of the three checks read the base
file and one reads the other.

`.gitleaks.dir.toml` extends the base file and adds one allowlist entry, which exempts
`.envrc`. That file holds the real credentials, which is the documented place for them, so the
working tree pass reported nine findings on a clean tree. A check that always fails teaches a
person to stop reading it.

One file cannot serve both passes, because gitleaks offers no flag that skips a git ignored
path. An entry in the base file would reach the pre-commit hook, and the hook is the one check
that catches `git add -f .envrc`. `.gitignore` covers `.envrc`, so that command is the only
route to a commit.

:::{warning}
Add a rule or an allowlist to `.gitleaks.toml`, not to `.gitleaks.dir.toml`. Every pass needs
them, and gitleaks merges both lists through `[extend]`. Moving the `.envrc` entry into the
base file would look like tidying, and it would remove the forced-add check.
`tests/test_gitleaks_config.py` asserts the split in both directions.
:::

`[extend] path` resolves against the current directory rather than against the file that holds
it. So `gitleaks dir --config .gitleaks.dir.toml` from a subdirectory reports
`failed to load extended config` and exits 2. `make` runs from the repository root, which
satisfies the requirement. A run by hand needs a `cd` to the root first.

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

merman is pinned in `mise.toml` rather than in `mise.docs.toml`, and that placement is
deliberate. The worker renders a Gantt chart for [the Jira summary comment](jira.md#the-chart),
through `sodbreak.mermaid`. The worker image installs `mise.toml` alone, so a docs-only pin
would leave the worker with no renderer. Both callers find the binary through
`sodbreak.mermaid.find_merman`.

merman needs a font, and a slim container image holds none. merman measures text with a real
font when it writes a PNG, and it discovers a system font by default. A laptop supplies one
already. A `debian:trixie-slim` image holds no font at all, so merman exits 3 with `selected
font sources contain no usable font faces`. So `docker/Dockerfile` installs
`fonts-dejavu-core` beside git and make. Without it the worker still runs, and the weekly
Jira comment posts its prose with no chart.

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
