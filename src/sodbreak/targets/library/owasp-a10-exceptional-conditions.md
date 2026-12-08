---
id: owasp-a10-exceptional-conditions
title: Mishandling of exceptional conditions
status: Enforced
description: An error path fails closed. No handler swallows an exception, and no error
  message leaks internal detail to a caller.
maturity: 6
edition: "2025"
tags: [security, owasp, reliability, errors]
references:
  - https://top10.owasp.org/2025/
  - https://top10.owasp.org/2025/A10_2025-Mishandling_of_Exceptional_Conditions/
evidence:
  globs: ["src/**/*.py"]
  greps: ["except:", "except Exception", "pass", "contextlib.suppress", "traceback",
    "str(exc)", "abort(", "return None", "finally", "retry"]
  commands: []
rubric:
  1: Bare except blocks swallow errors across the codebase. An error path can continue as
    though the operation succeeded.
  2: Exceptions are caught broadly. A handler logs nothing, or an error page returns a
    stack trace to the caller.
  3: Exceptions are caught by type in most places. One security relevant path fails open,
    or an error message carries an internal detail.
  4: Every handler catches a named type, logs the failure, and fails closed. A caller gets
    a generic message, and the detail stays in the log.
  5: Level 4 holds, and the error paths are tested. A test covers each failure branch,
    including the case where a dependency times out.
---

## Intent

This category is new in the 2025 edition, and it earns the slot. Most security controls are
a decision, and a decision that raises an exception has to land somewhere. Where it lands
decides whether the control held.

Three failures matter.

1. **Fail open.** An authorization check raises, a handler catches broadly, and the request
   continues. The check ran and decided nothing.
2. **The swallowed exception.** `except Exception: pass`. The operation failed, the caller
   got a success, and no log records it. This is the PEP 20 line "errors should never pass
   silently", which is why [[zen-errors-not-silent]] exists at a much lower maturity.
3. **The leaky message.** `return str(exc)` to an HTTP caller returns a file path, a query,
   or a library version.

The rule that covers all three: catch a named type, log the detail, fail closed, and return a
generic message.

## Evidence a council should look for

- `except:` and `except Exception` blocks, and what each one does next.
- A handler whose body is `pass`, or a `contextlib.suppress` on a broad type.
- Any error response that interpolates an exception string.
- The security relevant paths specifically: an authorization check, a token verification, and
  a signature check. Each must fail closed.
- A retry on a failure that is not transient, which hides the failure rather than handling it.
- Tests that force a failure branch.

## How to pick a level

Read what the handler does, not how broad it is. A broad catch that logs and re-raises is
fine. A narrow catch that returns `None` into a boolean check is a fail open bug.

This target overlaps [[zen-errors-not-silent]] by design. Score the security consequence
here, and leave the style judgment to that target. A swallowed exception in a logging helper
is a style finding. The same code in a permission check is a level 1 finding here.

Level 5 needs a test per failure branch. Quote one that forces a timeout.
