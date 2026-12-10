---
id: api-authn-authz
title: The API authenticates and authorizes every request
status: Enforced
description: Every API endpoint identifies its caller and checks the caller against the
  object. An unauthenticated request reaches only the documented public routes.
maturity: 4
tags: [security, api, authorization, authentication]
references:
  - https://owasp.org/API-Security/editions/2023/en/0x00-header/
  - https://top10.owasp.org/2025/A01_2025-Broken_Access_Control/
evidence:
  globs: ["src/**/web/api/**/*.py", "src/**/web/views/**/*.py", "src/**/web/app.py"]
  greps: ["@blp.route", "@app.route", "before_request", "login_required", "current_user",
    "abort(401", "abort(403", "api_key", "Authorization", "csrf"]
  commands: []
rubric:
  1: Every API endpoint answers an anonymous request. No authentication exists.
  2: Authentication exists for the web pages and not for the API. The API is the open door.
  3: The API authenticates. Authorization is per endpoint and hand written, and at least one
    endpoint trusts an id from the request.
  4: Every endpoint authenticates the caller and checks the caller against the object. The
    default is deny, and the public routes are an explicit, documented list.
  5: Level 4 holds and is tested. Each endpoint has a test for the anonymous case and the
    wrong caller case, and the health endpoint leaks no internal detail.
---

## Intent

This target is the API specific half of [[owasp-a01-access-control]] plus
[[owasp-a07-auth-failures]]. It exists separately because an API fails differently from a
web page.

Three reasons the API needs its own target.

1. **No session to lean on.** A browser carries a cookie. An API client carries a token, and
   the token path is usually added later and checked less.
2. **Ids in the path.** A REST API names its objects in the URL, so the object level check is
   the whole control. `/api/v1/cycles/42` must verify that this caller owns cycle 42.
3. **The public route list.** An API has a legitimate public surface, such as a health check.
   That surface must be a named list, not whatever happened to ship without a decorator.

The structural fix is the same as for the web path: deny by default, and make a public route
an opt in. A `before_request` hook that rejects an endpoint with no declared rule turns a
forgotten decorator into a failure rather than a hole.

## Evidence a council should look for

- Every API route declaration, and the authentication requirement on each.
- Whether a route that names an object id verifies ownership of that object.
- A default deny hook, and the explicit public route list beside it.
- The health endpoint, and what it returns. A health check that lists versions and
  configuration is an information leak.
- CSRF protection on any state changing route a browser can reach.
- Tests for the anonymous case and the wrong caller case.

## How to pick a level

List the endpoints and mark each one. Authenticated, authorized against the object, or open.
That table decides the level and is worth quoting in full.

The common finding is level 3: every endpoint authenticates, and one endpoint reads an id and
trusts it. Name that endpoint and the line.

Level 5 needs two negative tests per endpoint. Count them against the endpoint count.
