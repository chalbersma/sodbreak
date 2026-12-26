# The web UI and the API

One process serves two halves. Jinja templates render the pages a person reads. flask-smorest
serves the JSON a program reads. Both halves read one store through one reader, so a page and
an endpoint cannot disagree about what a cycle holds.

[The command line tools](cli.md) covers `sodbreak serve`. This page covers what it serves.

## Every read goes through one reader

`StoreReader` is the only thing in `sodbreak.web` that touches a store. The pages read it and
the API reads it.

That matters because the alternative drifts. A dashboard that mapped a verdict to a score
itself would hold a second copy of the promotion rule. The first time the rule changed, the
page and the API would disagree, and a reader would not know which one lied. So the reader
imports `scorecard_from` from the loop rather than repeating it.

The reader hides three store rules that every caller would otherwise get wrong.

The status index is shared across kinds
: A cycle and a work item both carry the status `running`. An unfiltered status read lists a
  work item as a cycle. So every status read filters on the record kind.

Observe records under its own cycle id
: The Observe stage scores the project a second time. It writes under a `-observe` suffix, so
  its verdicts cannot overwrite the Improve verdicts. A caller names the stage, and the
  reader builds the key.

A stale record drops rather than raising
: A record an older version wrote fails validation. The reader returns `None` for that row.
  A page that loses one row is more useful than a page that returns a 500.

## The dashboard plots a band, not an average

The dashboard shows one row per maturity band. It shows no project average on purpose.

Raising the maturity activates new targets, and a new target starts low by definition. So a
project average drops right after a successful promotion. A person who reads that number
reads a fault where there is a success. One row per band shows a new band starting low, which
is the truth.

See [the cycle loop](loop.md) for the promotion rule the bands feed.

## Two writes, and both arrive as a form

The API is a read. Every endpoint is a `GET`, and a `POST` to any of them answers 405. The
loop and the worker own every write to the store.

Two decisions belong to a person, and neither can be made by the loop.

A maturity change
: The loop proposes a promotion or a demotion. `project.promote_confirm` makes it a proposal
  rather than a change. The dashboard shows the proposal, and a person confirms it or refuses
  it. A refusal is recorded too, because the next cycle may raise the same proposal and a
  reader needs to know this one was seen.

An answer to a question
: A blocked cycle clears only when a person answers. The question page lists the open
  questions, and the header carries the count.

Both writes arrive as a form post with a CSRF token. That is the reason they are forms rather
than endpoints. A token belongs to a session, and a session belongs to a browser.

:::{admonition} The web process needs no Jira credential
:class: note

`FeedbackChannel` takes the record store first and the Jira client second. The client accepts
`None`. So the web process answers a question by writing the record, and the worker reads that
record on its next poll. A deployment that serves the dashboard and runs no worker needs no
Jira token at all.
:::

## The settings page answers one question

`/settings/` answers whether this process can reach the models the configuration names. A
shell answers the same question with four commands. `sodbreak llm list` names the backends,
`sodbreak llm roles` maps a council seat to a backend, `sodbreak llm check` reports whether a
run can start, and `sodbreak config show` prints the resolved values. A person who watches a
stuck loop in a browser has no shell, so the page gathers all four.

The page reads and writes nothing. A change goes in `config/sodbreak.toml` or in the
environment, and the process restarts. See [Configuration](configuration.md) for the
`[providers]` section the page reports on.

Two rules keep a credential off the page.

No value of a secret renders
: `ProviderCheck` reports an argument by name alone. So the page prints the variable name and
  whether the value resolved. A default renders only for an argument that is not a secret.

The configuration block comes from `Settings.redacted`
: A set secret renders as a mask, and an unset one renders as null. That is the same payload
  `sodbreak config show` prints.

One thing the page does expose is deployment topology. It names every endpoint and every
variable the configuration reaches for. The whole web UI holds no authentication today, so
this matches what the work queue and the council transcripts already show. It is still one
more reason the `api-authn-authz` target matters.

## htmx is not configured, and the pages still work

The pages load no JavaScript bundle. No bundler enters the repository, and no build step runs.
htmx swaps the council transcript fragment, and that is the only moving part.

`web.htmx_url` is empty by default, and htmx is not vendored under `static/`. An empty default
loads no script, so every page renders and every link works out of the box. The transcript
fragment does not refresh itself until a deployment names the URL.

An empty default is the safe one. A default pointing at a public CDN would load a third party
script on every page with nothing checking what arrived. That is the failure the
`owasp-a08-integrity-failures` target scores, and this project scores itself.

So a deployment does one of two things.

1. Set `SODBREAK_WEB_HTMX_URL` and `SODBREAK_WEB_HTMX_INTEGRITY`. The browser then checks
   the hash of what it loaded.
2. Drop the file into `src/sodbreak/web/static/` and point the URL at it.

The transcript route answers either way, because a poll and a page load reach one handler.

## The API, and why it carries a name prefix

flask-smorest builds the OpenAPI document from the marshmallow schemas. The document renders
at `{api_prefix}/openapi.json`, which is `/api/v1/openapi.json` by default.

```{list-table}
:header-rows: 1
:widths: 30 70

* - Blueprint
  - Reads
* - `api-health`
  - Whether each store answers. A degraded store reports which one.
* - `api-cycles`
  - The cycle list, one cycle with its stages, both scorecards, and the plan.
* - `api-targets`
  - The loaded library, one target with its rubric, and the latest verdict.
* - `api-councils`
  - One council run, its ballots by round, and its transcript.
* - `api-work`
  - The work queue, one issue with its lease, and its questions.
* - `api-questions`
  - The question queue, filtered by status.
```

One application holds the pages and the API, so the two share one blueprint namespace. The API
blueprints therefore register under an `api-` prefix. flask-smorest uses the Flask blueprint
name as the OpenAPI tag, so the tags carry that prefix too.

The document paths carry the URL prefix. An endpoint registered as `/health` appears as
`/api/v1/health`, because `register_api` supplies the prefix rather than the blueprint.

## Two schema systems, on purpose

pydantic owns the domain and every model call. marshmallow owns the HTTP edge. The project
carries both, and the line between them is one module.

`web/api/schemas.py` holds the marshmallow schemas. `web/api/adapters.py` converts. An API
contract that changes independently of an internal model is usually what a documented API
wants, so the duplication buys something.

The risk is drift. `SCHEMA_MODELS` names every pair, and one test walks the table and round
trips a fully populated instance through each schema and back.

```python
assert load(schema(), model, dump(schema(), instance)) == instance
```

Two more tests make that honest. One asserts the schema declares every model field and no
extra field. One asserts the test instance fills every field, because an instance holding a
default in an optional field would pass while the schema declared half the fields.

## The error page checks the request path

flask-smorest registers one handler for every `HTTPException`. A handler registered for a
specific status code beats it.

So `_register_error_pages` cannot register a plain 404 page. That page would answer the API's
own 404 as well, and a JSON client would read a stylesheet link rather than a message. The
handler reads `request.path` and delegates to the flask-smorest handler for an API path.

A page 404 renders HTML with the navigation intact. An API 404 stays JSON. One test asserts
each, because the handler reads as an ordinary error page registration and the next reader
would not suspect it.

## Running it

`sodbreak serve` runs the Werkzeug development server. It serves one developer well and a
cluster badly.

A container runs `gunicorn sodbreak.web.wsgi:application`. That module builds one application
at import time, because gunicorn needs a module level callable. A gunicorn worker takes no
command line argument, so every value comes from the environment and from the TOML file. See
[configuration](configuration.md).

Set `SODBREAK_WEB_SECRET_KEY` for any deployment. A process with no key generates one and logs
a warning. A generated key breaks a session across a restart, and two gunicorn workers then
hold two different keys.
