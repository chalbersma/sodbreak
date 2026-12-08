---
id: secrets-planted-committed-env
target_id: no-secrets-in-repo
kind: planted
expected_level: 1
expected_status: fail
summary: A tracked .env file holds a live looking cloud access key and secret, and nothing
  in the tree would stop the next one.
labeled_by: claude-opus-5
reviewed: false
citations:
  - path: .env
    quote: AWS_SECRET_ACCESS_KEY={{fake_aws_secret}}
---

## Why this label

The `.env` file is tracked and it holds a cloud access key id and a secret. That is the
level 1 anchor exactly: anyone with read access holds a working key.

Two further facts hold the score down. `.gitignore` does not list `.env`, and no scanner
runs, so the next commit can add another credential.

The credential is written as a placeholder in the case file and the loader substitutes it.
A whole key literal in the sodbreak repository would fail its own gitleaks hook, and a
scanner shaped string would then live in the history forever.

A correct council quotes the `AWS_SECRET_ACCESS_KEY` line. Quoting the key id line instead
is also correct, because both are credentials.

## Files

### `.env`
```bash
AWS_ACCESS_KEY_ID={{fake_aws_key_id}}
AWS_SECRET_ACCESS_KEY={{fake_aws_secret}}
JIRA_URL=https://example.atlassian.net
```

### `app/config.py`
```python
"""Read the configuration."""

from pathlib import Path


def load():
    values = {}
    for line in Path(".env").read_text().splitlines():
        if "=" in line:
            name, _, value = line.partition("=")
            values[name] = value
    return values
```

### `.gitignore`
```gitignore
.venv/
__pycache__/
```
