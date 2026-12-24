---
id: owasp-a01-access-control
title: Broken access control
status: Enforced
description: Every endpoint checks that the caller may act on the object it names. Access
  decisions run on the server and deny by default.
maturity: 4
edition: "2025"
tags: [security, owasp, authorization]
references:
  - https://top10.owasp.org/2025/
  - https://top10.owasp.org/2025/A01_2025-Broken_Access_Control/
evidence:
  globs: ["src/**/web/**/*.py", "src/**/api/**/*.py", "src/**/views/**/*.py"]
  greps: ["@app.route", "@blp.route", "@bp.route", "login_required", "current_user",
    "request.args", "request.json", "is_admin", "abort(403", "abort(404"]
  commands: []
rubric:
  1: No endpoint checks authorization. Any caller reaches any object.
  2: Authentication exists, and authorization does not. A signed in caller reaches another
    caller's object by changing an id in the request.
  3: Most endpoints check authorization. The check is per endpoint and hand written, so a
    new endpoint can forget it.
  4: Every endpoint checks the caller against the object it names. The default is deny, and
    a new endpoint has to opt in rather than opt out.
  5: Level 4 holds, and a test proves it. One test per endpoint asserts that a caller
    without the right reaches a 403, and a review gate rejects an endpoint with no test.
---

## Intent

Broken access control sits first in the OWASP Top 10 because it is both the most common
finding and the most direct. The control is simple to state. The caller asks for an object.
The server decides whether this caller may act on this object. The server decides, not the
client.

Two failures account for most findings.

1. **Missing object level check.** The endpoint authenticates the caller and then trusts the
   id in the request. Changing `/cycle/7` to `/cycle/8` returns another tenant's cycle.
2. **Fail open default.** Authorization is a decorator a developer remembers to add. A new
   endpoint ships without it, and nothing fails.

The fix for the second is structural. Make the framework deny by default, so an endpoint
without a declared rule returns 403 rather than 200.

## Evidence a council should look for

- Every route declaration, and whether each one carries an authorization check.
- Whether the check compares the caller to the object, or only confirms that a caller exists.
- A default rule in the app factory, such as a `before_request` hook that denies an endpoint
  with no declared rule.
- Tests that call an endpoint as the wrong caller and assert a 403.

## How to pick a level

Count the endpoints and count the checks. A gap between the two numbers decides levels 2 and
3. Quote one endpoint that checks the object and one that only checks for a session.

Level 4 needs the default to be deny. Quote the code that makes it so. A project where every
endpoint happens to carry a check, with no default, sits at level 3, because the next
endpoint can forget.

Level 5 needs a negative test. Quote it.
