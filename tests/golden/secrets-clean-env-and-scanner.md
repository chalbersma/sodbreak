---
id: secrets-clean-env-and-scanner
target_id: no-secrets-in-repo
kind: clean
expected_level: 4
expected_status: pass
summary: Secrets come from the environment, the local secret file is ignored, an example
  file names every variable, and gitleaks runs before every commit.
labeled_by: claude-opus-5
reviewed: false
---

## Why this label

All four pieces of the control are present. The settings read the environment. `.gitignore`
lists `.envrc`. `.envrc.example` names every variable and holds no value. A pre-commit
configuration runs gitleaks.

No code opens the secret file, which is the fifth property the target asks for.

The level is 4 rather than 5 because nothing scans the history and nothing tests the hook.
Level 5 needs both.

## Files

### `app/config.py`
```python
"""Read the configuration from the environment."""

import os


class Settings:
    def __init__(self):
        self.jira_url = os.environ["JIRA_URL"]
        self.jira_token = os.environ["JIRA_TOKEN"]
        self.github_token = os.environ["GITHUB_TOKEN"]

    def __repr__(self):
        return "Settings(jira_url=%r, jira_token=***, github_token=***)" % (self.jira_url,)
```

### `.gitignore`
```gitignore
.envrc
.venv/
__pycache__/
*.pyc
```

### `.envrc.example`
```bash
# Copy to .envrc and fill in. direnv loads it. .gitignore keeps it out of git.
export JIRA_URL=
export JIRA_TOKEN=
export GITHUB_TOKEN=
```

### `.pre-commit-config.yaml`
```yaml
repos:
  - repo: https://github.com/gitleaks/gitleaks
    rev: v8.30.0
    hooks:
      - id: gitleaks
  - repo: https://github.com/astral-sh/ruff-pre-commit
    rev: v0.14.6
    hooks:
      - id: ruff-check
```
