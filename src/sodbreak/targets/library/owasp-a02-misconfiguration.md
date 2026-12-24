---
id: owasp-a02-misconfiguration
title: Security misconfiguration
status: Enforced
description: Debug features stay off in production. Defaults are hardened, headers are set,
  and configuration carries no secret.
maturity: 5
edition: "2025"
tags: [security, owasp, configuration, deployment]
references:
  - https://top10.owasp.org/2025/
  - https://top10.owasp.org/2025/A02_2025-Security_Misconfiguration/
evidence:
  globs: ["src/**/config*.py", "src/**/web/app.py", "deploy/**/*.yaml", "docker/**",
    "*.toml", ".envrc.example"]
  greps: ["DEBUG", "debug=True", "SECRET_KEY", "ALLOWED_HOSTS", "CORS", "TESTING",
    "ssl", "X-Frame-Options", "Content-Security-Policy", "SESSION_COOKIE"]
  commands: []
rubric:
  1: Debug mode is on, a default credential ships in the repository, and no security header
    is set.
  2: Debug mode is off in production. A default secret still ships, or the error page shows
    a stack trace to a user.
  3: No default credential ships. Configuration is explicit. Security headers and cookie
    flags are partly set.
  4: Debug off, no default secret, error pages give nothing away, and the session cookie
    carries Secure, HttpOnly, and SameSite. A content security policy is set.
  5: Level 4 holds, and configuration is verified rather than assumed. A test asserts the
    production settings, and the deployment refuses to start on a missing required value.
---

## Intent

Security misconfiguration rose to second place in the 2025 edition. The reason is scope: a
misconfiguration applies to the whole surface at once, and it usually comes from a default
nobody changed.

Four defaults cause most of the harm.

1. **Debug mode in production.** A Flask app with `debug=True` serves an interactive
   debugger, which is remote code execution by design.
2. **A shipped default secret.** A session key with a fallback value signs a cookie any
   reader of the repository can forge.
3. **A verbose error page.** A stack trace tells an attacker the library versions and the
   file paths.
4. **Missing headers and cookie flags.** No `Secure` on a session cookie sends it over
   plain HTTP.

The control is not "set these four values". It is "make the production configuration
verifiable", so a missing value fails the start rather than the audit.

## Evidence a council should look for

- Whether debug mode can be on in production, and what sets it.
- A secret with a default value in code or in a committed configuration file.
- Session cookie flags: `Secure`, `HttpOnly`, and `SameSite`.
- Security response headers, and the content security policy if one exists.
- Whether a required setting with no value stops the process from starting.

## How to pick a level

Quote the line that sets debug mode and the line that supplies the secret. Those two decide
levels 1 through 3 on their own.

Level 4 needs each of debug, secret, error page, cookie flags, and a content security policy.
Name the one that is missing rather than rounding up.

Level 5 needs a test or a start up check. Quote it. A documented checklist is not
verification.
