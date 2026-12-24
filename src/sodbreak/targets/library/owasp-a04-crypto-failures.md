---
id: owasp-a04-crypto-failures
title: Cryptographic failures
status: Enforced
description: Data in transit uses TLS. Data at rest is encrypted. Secrets live outside the
  repository, and no code writes one to a log.
maturity: 5
edition: "2025"
tags: [security, owasp, cryptography, secrets]
references:
  - https://top10.owasp.org/2025/
  - https://top10.owasp.org/2025/A04_2025-Cryptographic_Failures/
evidence:
  globs: ["src/**/config*.py", "src/**/logging*.py", "deploy/**/*.yaml",
    "deploy/cloudformation/*.yaml", ".envrc.example", ".gitleaks.toml"]
  greps: ["SecretStr", "http://", "https://", "md5", "sha1", "verify=False", "ssl",
    "encrypt", "KmsKeyId", "SSEAlgorithm", "random.", "secrets."]
  commands: []
rubric:
  1: Secrets sit in the repository. Traffic runs over plain HTTP. A password hash uses MD5
    or SHA-1.
  2: Secrets come from the environment, and a log line still prints one. TLS is optional
    somewhere in the path.
  3: Secrets stay out of the repository and out of the logs. Storage encryption is on by
    default rather than by request.
  4: TLS everywhere, storage encrypted with a named key, secrets held in a secret manager,
    and every secret typed so a print cannot leak it.
  5: Level 4 holds, and a test proves the leak paths are closed. A test asserts a secret
    does not appear in a log line or a serialized model, and a secret scan runs pre-commit.
---

## Intent

Cryptographic failures is mostly a data protection category, and in a Python service the
findings cluster in three places rather than in the algorithms.

1. **A secret in the wrong place.** In the repository, in a log line, in an error message,
   or in a serialized model that reaches an API response.
2. **A missing transport.** One hop inside the cluster runs over plain HTTP, or an HTTP
   client passes `verify=False`.
3. **A weak primitive for a security purpose.** `random` instead of `secrets` for a token.
   MD5 or SHA-1 for a password or a signature.

The strongest available control is the type. A secret wrapped in a type that refuses to print
itself closes the log path, the error path, and the serialization path at once.

## Evidence a council should look for

- Whether secret settings use a type that masks the value, such as `SecretStr`.
- A log statement, an error message, or a model dump that could carry a secret.
- `verify=False` on an HTTP client, or a plain `http://` URL for a service call.
- `random` where a token or a nonce is generated.
- Storage encryption settings, and whether a key is named or the default applies.
- A secret scanner such as gitleaks, and whether it runs before a commit.

## How to pick a level

Search the logging and serialization paths first, because that is where a real leak usually
lives. Quote the field type for each secret setting.

Level 4 needs TLS, encryption at rest, a secret manager, and the masking type. Name whichever
is absent.

Level 5 needs a test that asserts the absence of a leak. Quote it.
