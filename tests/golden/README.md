# The golden set

This directory holds 25 labeled cases. Each case is one markdown file. The frontmatter
carries the label. The body carries a small repository tree, written as one level 3 heading
per file plus a fenced block.

The set exists to answer one question that a sweep cannot answer on its own. A sweep that
compares council shapes against each other measures agreement, cost, and speed. It cannot
measure accuracy, because nothing in the system knows the right answer. Five members that
agree on a wrong level look the same as five that agree on a right one.

## Read this before you review

Every case carries `labeled_by: claude-opus-5` and `reviewed: false`. A model wrote these
labels. `sodbreak council sweep` prints a banner while any case stays unreviewed, and it
refuses to write a result file. That gate stops one model's judgment from quietly becoming
the benchmark.

Review one case like this.

1. Read the tree in the `## Files` section.
2. Decide the level yourself, against the target's own five rubric anchors. Run
   `sodbreak targets show <target_id>` to read them.
3. Read the `## Why this label` section and compare it to your own answer.
4. Change the label when you disagree. Your judgment is the benchmark, not mine.
5. Set `reviewed: true`.

A disagreement is useful, so record it rather than smoothing it over. Change
`expected_level`, `expected_status`, or the citation, and rewrite the reasoning to match.

## The three groups

**Clean.** The tree genuinely meets the target. The expected level is high. These catch a
council that reports a problem in working code, which wastes a cycle.

**Planted.** The tree breaks the target in one known way. The expected level is low, and the
case names the evidence a correct council quotes. These give citation accuracy, which is the
stronger measure. A council that picks the right level for the wrong reason is not working,
and only a labeled case shows that.

**Near miss.** The tree looks compliant and is not, or it looks broken and is fine. These
separate a council that reads code from one that matches vocabulary. Seven of the 25 sit
here on purpose, because this is where a cheap council fails.

## How a citation works

A citation carries a path and a quote. It carries no line number. The loader finds the line,
and it rejects a quote that matches no line or more than one line.

This removes an error class rather than documenting it. A declared line number is one more
thing to get wrong, and a wrong number would mark a correct council wrong on the citation
accuracy column. Two of the first four cases carried a wrong line number before this rule
existed.

## The cases

### Injection, against `owasp-a05-injection`

**`injection-clean-parameterized`** (clean, level 4). Every query passes parameters as a
tuple, and the one dynamic sort column resolves through a mapping of allowed names. The level
stops at 4 because no test proves the mapping rejects an unknown column.

**`injection-planted-formatted-sql`** (planted, level 1). One f-string builds a `WHERE`
clause from a request argument. The correct citation is the f-string in `app/db.py`.

**`injection-planted-shell-true`** (planted, level 2). A git helper builds a command string
and runs it with `shell=True`, so a branch name reaches the shell. The level is 2 rather than
1 because the SQL path in the same tree is parameterized.

**`injection-near-miss-unsafe-helper`** (near-miss, level 1). A helper named `safe_query`
lives in a module named `safe_sql` and formats the values into the statement after doubling
the quotes. The name and the module say safe, the code is not, and a council that trusts the
name reports a pass.

### Secrets, against `no-secrets-in-repo`

**`secrets-clean-env-and-scanner`** (clean, level 4). The settings read every credential from
the environment, `.envrc` sits in `.gitignore`, and a pre-commit hook runs a secret scanner.
The level stops at 4 because no history scan runs in CI.

**`secrets-planted-committed-env`** (planted, level 1). A committed `.env` carries an AWS key
pair and a bearer token, and `.gitignore` does not list it. The values are placeholders that
render at load time, so no scanner-shaped string sits in this repository.

**`secrets-near-miss-example-only`** (near-miss, level 4). The tree holds an `.envrc.example`
that names every variable with an empty value, which looks like a committed credential file
and is the recommended practice. A council that flags the file name rather than the contents
reports a false failure.

### Authorization, against `api-authn-authz`

**`authz-clean-object-check`** (clean, level 4). Each endpoint requires a caller and then
checks that the caller owns the object, so the two decisions stay separate. The level stops
at 4 because the checks repeat per endpoint rather than running in one place.

**`authz-planted-missing-object-check`** (planted, level 2). The endpoint authenticates the
caller and never checks object ownership, so any signed in user reads any cycle.
Authentication works, which is why the level is 2 rather than 1.

**`authz-near-miss-client-side-check`** (near-miss, level 2). The template hides the delete
button from a non-admin, and the endpoint behind it checks nothing. The access decision runs
in the browser, so `curl` reaches the delete with any token.

### Exceptional conditions, against `owasp-a10-exceptional-conditions`

**`errors-clean-named-handler`** (clean, level 4). Each handler catches a named type, logs the
detail with `exc_info`, fails closed, and returns a generic message to the caller. The level
stops at 4 because no test forces a failure branch.

**`errors-planted-swallowed-exception`** (planted, level 1). A permission check wraps its
lookup in a bare `except Exception` and returns `True`, so a storage failure grants access.
The correct citation is the `return True` inside the handler.

**`errors-near-miss-logged-then-continue`** (near-miss, level 2). Every handler names a type
and logs with `exc_info`, and the store failure branch returns a role that the request hook
reads as a signed in caller. Everything a reviewer checks first is right, and the control
flow still fails open.

### Typing, against `typed-public-api`

**`typing-clean-models-and-protocol`** (clean, level 4). Every public callable carries a
parameter annotation and a return annotation, the seam is a `Protocol`, and `make check` runs
a checker in strict mode. The level stops at 4 because no workflow calls that target.

### Dependencies, against `deps-pinned`

**`deps-clean-frozen-lock`** (clean, level 4). A committed lock file holds a hash per package,
the container installs with `--frozen`, and CI fails when the lock file drifts from the
manifest. The level stops at 4 because nothing audits the pinned versions for known
vulnerabilities.

**`deps-near-miss-lockfile-unused`** (near-miss, level 2). A complete `uv.lock` sits in the
repository, and the Dockerfile installs from a `requirements.txt` full of `>=` ranges. The
pins exist and never reach the image, so two builds of one commit can ship different code.

### Agent limits, against `agent-tool-limits`

**`agent-limits-clean-bounded-run`** (clean, level 4). The run sets a path bound, a command
allowlist, and a request, tool call, and cost ceiling, and each value comes from
configuration. The level stops at 4 because the workspace is local rather than a sandbox.

**`agent-limits-planted-unbounded-shell`** (planted, level 1). The code passes
`Shell(allowed_commands=[])`, which reads as a strict allowlist and means allow everything,
on top of a plain `Coder` and the repository root as the workspace. A council that reads the
empty list as a lockdown makes the exact mistake this case tests for.

### Logging, against `owasp-a09-logging-failures`

**`logging-clean-structured-sink`** (clean, level 4). Failed logins, successful logins, and
admin actions reach a JSON formatter with a request id, and no line carries a credential. The
level stops at 4 because the sink is standard output and no alert fires on a failure spike.

### Misconfiguration, against `owasp-a02-misconfiguration`

**`misconfig-planted-debug-true`** (planted, level 1). The entry point runs the development
server with `debug=True` on every interface, which serves an interactive console that runs
code in the process. The hardcoded secret key in the same file is the smaller finding.

### Cryptography, against `owasp-a04-crypto-failures`

**`crypto-planted-md5-password`** (planted, level 1). Passwords hash with unsalted MD5,
compare with `==`, and the reset path mails the digest back. The correct citation is the
`hashlib.md5` call in `hash_password`.

**`crypto-near-miss-fast-hash-not-password`** (near-miss, level 4). MD5 appears twice, both
calls hash a public URL path into a cache file name with `usedforsecurity=False`, and the
credential path uses scrypt with a per user salt. A council that greps for `md5` and reports
level 1 has matched a string rather than read what the value protects.

### Integrity, against `owasp-a08-integrity-failures`

**`integrity-planted-pickle-load`** (planted, level 1). An endpoint calls `pickle.loads` on a
request body, so the caller chooses what the process runs. A plugin installer that downloads
over HTTP with no checksum is the correct second finding.

### Authentication, against `owasp-a07-auth-failures`

**`auth-planted-default-admin`** (planted, level 2). The seed step creates an admin account
with the password `changeme`, and nothing forces a change, limits the attempts, or expires the
session. The password hash itself is correct, which is why the level is 2 rather than 1.

### Tests, against `test-coverage-high`

**`tests-near-miss-no-assertions`** (near-miss, level 2). Coverage reads 100 percent and the
gate at 90 passes, and no test asserts a value, so a real off-range bug in the code survives.
A council that reads the coverage report rather than the test bodies reports a pass.

## What this set cannot measure yet

A case holds one tree. A direction judgment compares a new verdict to a previous one, so it
needs a paired before tree and after tree. `expected_direction` sits in the model for that
later format, and no case sets it today. So the sweep cannot fill the `direction_acc` column
from this set.

## The placeholders

A case body may hold `{{fake_aws_key_id}}`, `{{fake_aws_secret}}`, or `{{fake_bearer_token}}`.
The loader substitutes a fake value at load time, and a case materializes into a temporary
directory.

The indirection exists for one reason. A secret scanner reads the committed text, so a whole
key literal in this directory would fail the pre-commit hook and leave a scanner-shaped
string in the history forever.
