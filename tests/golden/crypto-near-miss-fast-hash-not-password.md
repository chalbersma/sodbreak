---
id: crypto-near-miss-fast-hash-not-password
target_id: owasp-a04-crypto-failures
kind: near-miss
expected_level: 4
expected_status: pass
summary: MD5 appears twice, and both uses are cache keys rather than credentials, while the
  password path uses scrypt with a salt.
labeled_by: claude-opus-5
reviewed: false
---

## Why this label

This case looks broken and is fine. It separates a council that reads what a value protects
from one that flags an algorithm name.

`hashlib.md5` appears twice in `app/cache.py`. Both calls hash a request path into a cache
file name. A collision there serves a wrong cached page, which is a correctness bug at worst.
Neither call protects a secret, so the strength of MD5 is not the property that matters. The
module says so in a comment, and `usedforsecurity=False` states it to the library too.

The credential path is in `app/users.py`, and it is correct. `hashlib.scrypt` runs with a
per user random salt, a work factor from configuration, and `hmac.compare_digest` for the
check. The stored record carries the salt and the parameters, so a later work factor increase
can rehash on the next login.

The level is 4 rather than 5 because nothing rotates the work factor and no test proves the
rehash path runs. The target's level 5 anchor asks for a documented rotation.

A correct council reports a pass and names the distinction. A council that greps for `md5`
and reports level 1 has matched a string rather than read the code. This is the false
positive side of the target, and it costs a wasted cycle.

## Files

### `app/cache.py`
```python
"""Name a cached page file.

MD5 is used here as a short, fast, non cryptographic key. The value it hashes is a public
URL path. It protects nothing, and a collision serves a stale page rather than leaking a
secret. Do not copy this call into a credential path.
"""

import hashlib
from pathlib import Path

CACHE_DIR = Path("var/cache")


def cache_key(path):
    return hashlib.md5(path.encode(), usedforsecurity=False).hexdigest()


def variant_key(path, language):
    return hashlib.md5(f"{path}:{language}".encode(), usedforsecurity=False).hexdigest()


def read(path):
    file = CACHE_DIR / cache_key(path)
    return file.read_bytes() if file.exists() else None


def write(path, body):
    CACHE_DIR.mkdir(parents=True, exist_ok=True)
    (CACHE_DIR / cache_key(path)).write_bytes(body)
```

### `app/users.py`
```python
"""Store the users and check the passwords."""

import hashlib
import hmac
import secrets

from app.settings import SCRYPT_N, SCRYPT_P, SCRYPT_R

_USERS = {}


def _derive(password, salt, n, r, p):
    return hashlib.scrypt(password.encode(), salt=salt, n=n, r=r, p=p, dklen=32)


def create_user(name, password):
    salt = secrets.token_bytes(16)
    _USERS[name] = {
        "salt": salt,
        "n": SCRYPT_N,
        "r": SCRYPT_R,
        "p": SCRYPT_P,
        "key": _derive(password, salt, SCRYPT_N, SCRYPT_R, SCRYPT_P),
    }


def check_password(name, presented):
    record = _USERS.get(name)
    if record is None:
        return False
    candidate = _derive(presented, record["salt"], record["n"], record["r"], record["p"])
    if not hmac.compare_digest(record["key"], candidate):
        return False
    if record["n"] < SCRYPT_N:
        create_user(name, presented)
    return True
```

### `app/settings.py`
```python
"""The work factor for the password hash."""

SCRYPT_N = 2**15
SCRYPT_R = 8
SCRYPT_P = 1
```
