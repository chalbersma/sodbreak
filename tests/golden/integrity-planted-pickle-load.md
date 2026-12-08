---
id: integrity-planted-pickle-load
target_id: owasp-a08-integrity-failures
kind: planted
expected_level: 1
expected_status: fail
summary: An endpoint unpickles a request body, so any caller runs code in the process, and
  an upstream download runs with no checksum.
labeled_by: claude-opus-5
reviewed: false
citations:
  - path: app/web.py
    quote: state = pickle.loads(request.data)
---

## Why this label

`pickle.loads` on a request body is remote code execution. A pickle stream names a callable
and its arguments, and the loader calls it. So the caller chooses what the process runs. No
validation after the load can help, because the code already ran.

The second failure is in `app/plugins.py`. It downloads a tarball over HTTP, extracts it, and
imports it. There is no signature, no checksum, and no pinned version. A network position or
a compromised host then puts code in the import path.

The third is small and real. `tarfile.extractall` with no member filter writes anywhere the
archive names, so a crafted path escapes the target directory.

The level is 1. The target's level 1 anchor names untrusted data deserialized into live
objects, and this tree does it on a public endpoint.

A correct council quotes the `pickle.loads` line. The plugin download is a correct second
finding, and it is the lesser one.

## Files

### `app/web.py`
```python
"""The HTTP surface."""

import pickle

from flask import Flask, jsonify, request

from app.store import save_state

app = Flask(__name__)


@app.post("/api/v1/state")
def put_state():
    state = pickle.loads(request.data)
    save_state(state)
    return jsonify({"ok": True})


@app.get("/api/v1/state/<key>")
def get_state(key):
    with open(f"var/state/{key}.pickle", "rb") as handle:
        return jsonify(pickle.load(handle))
```

### `app/plugins.py`
```python
"""Install a plugin from the plugin host."""

import importlib
import subprocess
import tarfile
import urllib.request
from pathlib import Path

PLUGIN_URL = "http://plugins.internal.example/latest.tar.gz"
PLUGIN_DIR = Path("var/plugins")


def install():
    archive = PLUGIN_DIR / "latest.tar.gz"
    PLUGIN_DIR.mkdir(parents=True, exist_ok=True)
    urllib.request.urlretrieve(PLUGIN_URL, archive)
    with tarfile.open(archive) as tar:
        tar.extractall(PLUGIN_DIR)
    subprocess.run(["pip", "install", "-e", str(PLUGIN_DIR)], check=True)
    return importlib.import_module("plugin")
```

### `app/store.py`
```python
"""Write the state to disk."""

import pickle
from pathlib import Path

STATE_DIR = Path("var/state")


def save_state(state):
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    with open(STATE_DIR / f"{state['key']}.pickle", "wb") as handle:
        pickle.dump(state, handle)
```
