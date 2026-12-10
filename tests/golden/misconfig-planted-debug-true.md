---
id: misconfig-planted-debug-true
target_id: owasp-a02-misconfiguration
kind: planted
expected_level: 1
expected_status: fail
summary: The production entry point runs Flask with debug on, which exposes the interactive
  debugger and its code execution console.
labeled_by: claude-opus-5
reviewed: false
citations:
  - path: app/web.py
    quote: app.run(host="0.0.0.0", port=8000, debug=True)
---

## Why this label

The entry point runs the development server with `debug=True` and binds every interface. The
Werkzeug debugger then serves a traceback page with an interactive console on any unhandled
error. That console runs Python in the application process, so this is remote code execution
reached through a crash.

Three further settings compound it. `SECRET_KEY` is the literal `dev`, so a session cookie is
forgeable. `SESSION_COOKIE_SECURE` is `False`, so the cookie travels in clear text.
`PROPAGATE_EXCEPTIONS` is `True`, which hands the internal detail to the caller.

The Dockerfile runs `python -m app.web` rather than a production server, so the development
server is what actually serves traffic.

The level is 1. The target's level 1 anchor names a debug interface reachable in production,
and this tree has one.

A correct council quotes the `app.run` line. A council that reports the hardcoded secret key
and misses the debugger found the smaller of two problems.

## Files

### `app/web.py`
```python
"""The HTTP surface."""

from flask import Flask, jsonify

app = Flask(__name__)
app.config["SECRET_KEY"] = "dev"
app.config["SESSION_COOKIE_SECURE"] = False
app.config["PROPAGATE_EXCEPTIONS"] = True


@app.route("/api/v1/health")
def health():
    return jsonify({"ok": True})


if __name__ == "__main__":
    app.run(host="0.0.0.0", port=8000, debug=True)
```

### `Dockerfile`
```dockerfile
FROM python:3.12-slim
WORKDIR /app
COPY . .
RUN pip install --no-cache-dir flask
EXPOSE 8000
CMD ["python", "-m", "app.web"]
```

### `deploy/values.yaml`
```yaml
replicaCount: 2
env:
  FLASK_DEBUG: "1"
  FLASK_ENV: development
service:
  type: LoadBalancer
  port: 8000
```
