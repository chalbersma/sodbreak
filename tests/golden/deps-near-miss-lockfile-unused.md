---
id: deps-near-miss-lockfile-unused
target_id: deps-pinned
kind: near-miss
expected_level: 2
expected_status: fail
summary: A full lock file sits in the repository, and the container installs from a loose
  requirements file, so the pins never reach the image.
labeled_by: claude-opus-5
reviewed: false
citations:
  - path: Dockerfile
    quote: pip install --no-cache-dir -r requirements.txt
---

## Why this label

A council that looks for a lock file finds one, and reports a high level. The lock file does
not reach the image.

`uv.lock` is present, committed, and complete. It names an exact version and a hash per
package. The manifest pins exact versions too.

The Dockerfile then installs from `requirements.txt`, which carries `>=` ranges. So the
running image holds whatever the index served on build day. Two builds of one commit can
ship different code, which is the exact failure the target names.

The CI workflow repeats the mistake. It installs from the same loose file, so the tests run
against a different tree than the one the lock file describes.

The level is 2. A lock file exists, which is why this is not level 1. Nothing installs from
it, which is why it is not level 3.

A correct council quotes the `pip install` line in the Dockerfile and says the lock file is
unused. A council that reports level 4 because `uv.lock` exists has matched a file name
rather than read the build.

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

### `requirements.txt`
```text
flask>=3.0
pydantic>=2.0
gunicorn
```

### `Dockerfile`
```dockerfile
FROM python:3.12-slim AS runtime
WORKDIR /app
COPY requirements.txt ./
RUN pip install --no-cache-dir -r requirements.txt
COPY . .
CMD ["gunicorn", "app.web:app"]
```

### `.github/workflows/ci.yml`
```yaml
name: ci
on: [push, pull_request]
jobs:
  test:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v4
      - run: pip install -r requirements.txt
      - run: pytest
```
