---
id: owasp-a07-auth-failures
title: Authentication failures
status: Enforced
description: Identity is proved before a session starts. Sessions expire, credentials
  survive a brute force attempt, and no default account exists.
maturity: 4
edition: "2025"
tags: [security, owasp, authentication]
references:
  - https://top10.owasp.org/2025/
  - https://top10.owasp.org/2025/A07_2025-Authentication_Failures/
evidence:
  globs: ["src/**/web/**/*.py", "src/**/auth*.py", "src/**/config*.py",
    "src/**/web/templates/**"]
  greps: ["login", "logout", "session", "password", "hash", "bcrypt", "argon2",
    "oidc", "oauth", "token", "PERMANENT_SESSION_LIFETIME", "rate", "csrf"]
  commands: []
rubric:
  1: No authentication exists, or a shared static credential serves every caller.
  2: Authentication exists with a weak store. A password hash uses a fast algorithm, or a
    default account ships.
  3: Credentials are stored with a slow hash, or identity comes from an external provider.
    Sessions do not expire, and no rate limit guards the login.
  4: Identity comes from a provider or from a slow hash. Sessions expire, logout invalidates
    the session, and a rate limit guards the login path.
  5: Level 4 holds with a second factor available, and the paths are tested. A test covers
    login, logout, expiry, lockout, and the session fixation case.
---

## Intent

Authentication proves who the caller is. Authorization, which is
[[owasp-a01-access-control]], decides what that caller may do. This target covers the first
one only.

Four failures carry most of the risk.

1. **A weak credential store.** A fast hash such as SHA-256 on a password is a brute force
   invitation. Use argon2 or bcrypt, or delegate to a provider.
2. **An immortal session.** A session with no expiry turns one stolen cookie into permanent
   access.
3. **No rate limit on login.** Unlimited attempts make a weak password a certainty.
4. **A default account.** A shipped admin credential is the single most reliable finding in
   any assessment.

The cheapest strong answer is delegation. An OIDC provider owns the password, the second
factor, and the lockout, and the application owns the session only.

## Evidence a council should look for

- Where identity comes from: a local credential store or an external provider.
- The hash algorithm, if a credential is stored locally.
- Session lifetime, and whether logout invalidates the session on the server.
- A rate limit or a lockout on the login path.
- Any default, seeded, or fallback account.
- Whether the session identifier changes after a login, which closes session fixation.

## How to pick a level

Find the credential path first. A fast hash or a shipped default account caps the score at
level 2, whatever else is present.

Levels 3 and 4 separate on expiry and rate limiting. Quote the setting that sets the session
lifetime. An absent setting means the framework default applies, so name the default rather
than assuming it is safe.

Level 5 needs tests on each path. A second factor with no test is level 4.
