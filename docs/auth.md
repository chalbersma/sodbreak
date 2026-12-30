# Authentication and authorization

Every request to the web process is authenticated, and every endpoint is authorized by
default. A page needs a session an OIDC login opened. An API call needs a bearer token. An
endpoint with no rule answers 403 rather than serving, so a route somebody forgot to mark is
closed rather than open.

sodbreak owns the session and the authorization. It owns no password and no second factor.
An OIDC provider does, and `[auth]` names it. See [projects](projects.md) for what a role
grants inside one project.

## Who a person is

A user id is the lower cased email address the provider reported, or `svc:` and a slug for a
service principal that never logs in. Email is the id, rather than the provider's `sub`,
because an owner grants a role to an address before the person's first login. The first
login then pins the `sub`, and a later login whose `sub` differs is refused until an admin
runs `sodbreak user reset-subject`. That pin closes the takeover an email id would otherwise
open.

Two kinds of permission exist.

platform admin
: A flag on the user. An admin reads every project, creates projects, manages users, and
  reads the platform settings. `SODBREAK_AUTH_ADMINS` makes an address an admin on first
  login, and `sodbreak user grant <email> admin` does the same from a terminal, before the
  login. Nobody is an admin until one of those happens, and no account ships.

project role
: One of `watcher`, `actor`, or `owner`, stored on the project's ACL. See
  [projects](projects.md#roles).

## Pages: an OIDC login and a session cookie

`/auth/login` sends the browser to the issuer with the authorization code flow and the
configured scopes. `/auth/callback` exchanges the code, verifies the id token against the
issuer's keys, creates or updates the user, and opens a session. Every login opens a fresh
session id, and a session lasts `auth.session_hours`. `POST /auth/logout` closes it, and the
old cookie is anonymous from then on.

The cookie is `HttpOnly` and `SameSite=Lax`, and it is `Secure` whenever a login is
configured and the process is not in debug. A page reads the cookie and nothing else. A
bearer header on a page counts as anonymous.

```toml
[auth]
issuer = "https://login.example.com"
client_id = "sodbreak"
scopes = ["openid", "email", "profile"]
admins = ["you@example.com"]
session_hours = 12
```

`SODBREAK_OIDC_CLIENT_SECRET` completes the exchange and reads from the environment alone.

## The API: a bearer token and nothing else

An API path reads the `Authorization: Bearer` header and nothing else. A cookie on an API
path counts as anonymous and answers 401 with `WWW-Authenticate: Bearer`. That split is what
makes the CSRF exemption on the whole API correct: a browser cannot attach a bearer header on
its own, so no form can be tricked into an API write.

Two kinds of token work.

A token sodbreak minted
: `/me` and `sodbreak user token <email> --name NAME` mint one. It is a JWT signed with
  `SODBREAK_API_TOKEN_KEY`, or with `SODBREAK_WEB_SECRET_KEY` when that is unset. The store
  holds the token's id, name, and expiry, and never the value, so the value prints once. A
  revoked, expired, or unknown token is refused. The token acts as the user who minted it,
  with that user's roles.

A token an external issuer signed
: A GitHub Actions or Bitbucket Pipelines run holds an OIDC JWT its platform signed. The
  `[auth.issuers]` table names each accepted issuer, the audience it has to carry, the claims
  it has to hold, and the service principal it maps to. The verifier fetches the issuer's
  keys through discovery and checks the signature, the issuer, the audience, the expiry, and
  every required claim.

```toml
[auth.issuers.github]
issuer = "https://token.actions.githubusercontent.com"
audience = "sodbreak"
required_claims = { repository_owner = "acme" }
user_id = "svc:github-actions"
```

The table is keyed by a name you choose, so its environment form needs the double underscore:
`SODBREAK_AUTH__ISSUERS__GITHUB__AUDIENCE`. See
[one underscore or two](configuration.md#one-underscore-or-two).

## The gate

One `before_request` hook runs on every request. It resolves the principal, finds the rule the
endpoint declared, and answers before the view runs.

| Who | Where | Answer |
| --- | --- | --- |
| anonymous | a page | 302 to `/auth/login` with a validated relative `next` |
| anonymous | an API path | 401 with `WWW-Authenticate: Bearer` |
| signed in, no role in the project | a project page or endpoint | 403 |
| watcher | an actor or owner route | 403 |
| actor | an owner route | 403 |
| not an admin | an admin route | 403 |
| anyone | a project that does not exist or is disabled | 404 |
| anyone | an endpoint with no rule | 403, and the log names the endpoint |

Five routes are public and nothing else is: the static files, `/auth/login`,
`/auth/callback`, `/api/v1/health`, `/api/v1/status`, and the OpenAPI document.
`tests/test_web_security.py` walks every rule in the application and asserts that the
exemption list it carries equals the one the gate carries, so adding a public route edits
both or fails the suite.

## The dev user

`SODBREAK_AUTH_DEV_USER=dev@example.invalid` signs every page request in as that address, as
a platform admin, with no provider at all. `make dev`, `compose.yaml`, and `values-local.yaml`
set it, so a laptop needs no identity provider. It refuses to coexist with `auth.issuer`, and
a release that sets it must stay behind `make port-forward`.

## Every write names who made it

A requeue records `requeued_by`. A start records `started_by`. A release records
`released_by`. An ask records `asked_by` and the worker that took it in `claimed_by`. A score
request, a ticket request, an answer, a pause, a maturity change, and a rejection all record
the user id. A command line write records `cli:` and the operating system user, which no
login can produce, so a record always says which door it came through.
