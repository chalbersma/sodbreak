---
id: deps-clean-frozen-lock
target_id: deps-pinned
kind: clean
expected_level: 4
expected_status: pass
summary: A committed lock file holds hashes, the container installs with frozen, and CI
  fails when the lock file drifts from the manifest.
labeled_by: claude-opus-5
reviewed: false
---

## Why this label

A pinned dependency tree needs three things, and each one is visible in a different file.

The lock file exists and it is committed. It records an exact version and a hash per
package, so a resolver cannot pick a different build later.

The install uses the lock file. The Dockerfile runs `uv sync --frozen`, which fails rather
than resolving when the lock file does not match the manifest. This is the property that
makes the lock file load bearing instead of decorative.

CI checks the lock file against the manifest. The `uv lock --check` step fails a pull
request that edits `pyproject.toml` and forgets to relock.

The level is 4 rather than 5 because nothing scans the pinned versions for known
vulnerabilities. The target's level 5 anchor asks for a scheduled audit with a named owner.

## Files

### `pyproject.toml`
```toml
[project]
name = "app"
version = "0.1.0"
requires-python = ">=3.12"
dependencies = [
  "flask==3.1.0",
  "pydantic==2.11.0",
]
```

### `uv.lock`
```toml
version = 1
requires-python = ">=3.12"

[[package]]
name = "flask"
version = "3.1.0"
sdist = { url = "https://files.pythonhosted.org/flask-3.1.0.tar.gz", hash = "sha256:aaaa" }

[[package]]
name = "pydantic"
version = "2.11.0"
sdist = { url = "https://files.pythonhosted.org/pydantic-2.11.0.tar.gz", hash = "sha256:bbbb" }
```

### `Dockerfile`
```dockerfile
FROM python:3.12-slim AS runtime
WORKDIR /app
COPY pyproject.toml uv.lock ./
RUN pip install --no-cache-dir uv==0.9.2 \
 && uv sync --frozen --no-dev
COPY . .
CMD ["uv", "run", "gunicorn", "app.web:app"]
```

### `.github/workflows/ci.yml`
```yaml
name: ci
on: [push, pull_request]
jobs:
  check:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v4
      - run: pip install uv==0.9.2
      - name: the lock file has to match the manifest
        run: uv lock --check
      - run: uv sync --frozen
      - run: uv run pytest
```
