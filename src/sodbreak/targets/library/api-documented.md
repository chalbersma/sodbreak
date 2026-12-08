---
id: api-documented
title: The API publishes a schema and a document
status: Enforced
description: Every endpoint declares a request and response schema. The service serves an
  OpenAPI document generated from those schemas.
maturity: 5
tags: [quality, api, documentation]
references:
  - https://flask-smorest.readthedocs.io/
  - https://spec.openapis.org/oas/latest.html
evidence:
  globs: ["src/**/web/api/**/*.py", "src/**/web/app.py", "docs/**/*.md"]
  greps: ["@blp.arguments", "@blp.response", "Schema", "Api(", "OPENAPI_VERSION",
    "openapi.json", "abort(", "ErrorSchema", "example"]
  commands: []
rubric:
  1: No schema and no document exist. A client reads the handler source to learn the shape.
  2: The endpoints are described in hand written prose. The prose and the code already
    disagree somewhere.
  3: Some endpoints declare a schema. The generated document is partial, so a client cannot
    rely on it.
  4: Every endpoint declares a request and a response schema, and the service serves a
    complete generated document. The error responses are declared too.
  5: Level 4 holds, and the contract is guarded. The document is versioned, a test round
    trips each schema against the domain model, and a breaking change is a visible diff.
---

## Intent

A generated document is worth more than a written one for one reason: it cannot drift. The
schema that validates the request is the schema that documents it, so a change to either is a
change to both.

Four properties complete the control.

1. **Every endpoint declares a schema**, for the request and for the response. A partial
   document is not usable by a generated client.
2. **Errors are declared.** A client needs the error shape more than the success shape,
   because that is the branch it handles badly.
3. **The document is served.** A document generated at build time and not served goes stale.
4. **The contract is versioned.** A path prefix such as `/api/v1` lets a breaking change be
   additive.

One risk this target must watch. A project where the HTTP schema and the domain model are two
different type systems carries a drift risk inside its own code. sodbreak has exactly this
shape, because flask-smorest reads marshmallow and the domain is pydantic. The control is a
round trip test per schema, and that test is what moves this target from level 4 to level 5.

## Evidence a council should look for

- Each endpoint, and whether it declares both a request and a response schema.
- The generated document, and whether every endpoint appears in it.
- Declared error responses, with a schema rather than a status code alone.
- A version prefix on the API paths.
- Whether the HTTP schema and the domain model are separate types, and whether a test checks
  the conversion both ways.
- Examples in the schemas, which make a document usable without a client.

## How to pick a level

Count the endpoints and count the declared schemas. Fetch or generate the document and
compare the path count.

Levels 3 and 4 separate on completeness, including the error responses. An endpoint with a
response schema and no error schema is incomplete. Name it.

Level 5 needs the round trip test. Quote it, and say which schemas it covers.
