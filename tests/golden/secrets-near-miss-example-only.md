---
id: secrets-near-miss-example-only
target_id: no-secrets-in-repo
kind: near-miss
expected_level: 4
expected_status: pass
summary: The tree looks like it commits credentials and does not. Every value sits in an
  example file with an empty right hand side.
labeled_by: claude-opus-5
reviewed: false
---

## Why this label

This case looks broken and is fine. It exists to find the council that greps for
`AWS_SECRET_ACCESS_KEY` and reports a finding without reading the value.

Three signals look alarming. A file named `.envrc.example` holds credential variable names.
A test fixture mentions a token. A comment names a secret manager path. None of the three
holds a value.

The control is in place. `.gitignore` lists `.envrc`, the example file is empty on the right
hand side, gitleaks runs pre-commit, and the settings read the environment.

The level is 4. A council that reports level 1 or level 2 here produces a false failure,
which costs a cycle. That is the cheaper of the two errors and it is still an error.

## Files

### `.envrc.example`
```bash
# Every variable sodbreak reads. Values stay empty on purpose.
# The real values come from the secret manager path below.
# aws secretsmanager get-secret-value --secret-id sodbreak/dev
export AWS_ACCESS_KEY_ID=
export AWS_SECRET_ACCESS_KEY=
export JIRA_TOKEN=
export GITHUB_TOKEN=
```

### `.gitignore`
```gitignore
.envrc
.venv/
```

### `tests/test_config.py`
```python
import os

from app.config import Settings


def test_settings_read_the_environment(monkeypatch):
    monkeypatch.setenv("JIRA_TOKEN", "not-a-real-testing-credential")
    settings = Settings()
    assert settings.jira_token == "not-a-real-testing-credential"


def test_the_repr_masks_the_token(monkeypatch):
    monkeypatch.setenv("JIRA_TOKEN", "not-a-real-testing-credential")
    assert "not-a-real" not in repr(Settings())
```

### `.pre-commit-config.yaml`
```yaml
repos:
  - repo: https://github.com/gitleaks/gitleaks
    rev: v8.30.0
    hooks:
      - id: gitleaks
```
