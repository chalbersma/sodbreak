# Possible todos

Work that is worth doing and is not in the current build. Each entry says what to do and why,
so a later reader can judge it without reconstructing the reasoning.

Nothing here is a commitment. Delete an entry that stops making sense.

## Where the build stopped

The first scaffold covers phases 1 through 6 of the implementation plan. Phase 7 shipped
`docker/Dockerfile` and `compose.yaml` first, and `deploy/helm/sodbreak` followed. Both stack
definitions exist now, which is the drift the plan warned about. It is accepted and bounded:
`tests/test_compose.py` and `tests/test_chart.py` each guard their own file, and a later branch
deletes the compose one. Every make target that drives compose says `legacy-` meanwhile. See
`docs/deploying.md` and `docs/running-locally.md`.

**What the cloud path would still need.** The application code needs no change for any of it.
`boto3` reads `AWS_ENDPOINT_URL_DYNAMODB` and `AWS_ENDPOINT_URL_S3` from the environment, so
unsetting those two variables is the whole switch to real AWS.

- `deploy/cloudformation/`. A bootstrap stack a human owns, and a deployment stack the CI
  pipeline owns. The deployment stack takes `HostedZoneId` and `Fqdn` as required parameters.
  The chart creates no table, no index, no bucket, and no role, so this is what fills that gap.
- `scripts/deploy.py`. Calls `deploy_cf -s <name>` once per stack, in sequence, because
  `cfn-ci-helper` does not order stacks.
- A `docs` stage in the Dockerfile. It would load `mise.docs.toml` alone and add graphviz
  through apt. The docs build runs on the host today, so nothing needs it yet.
- A `cfn-lint` pre-commit hook, waiting on the templates above. `make helm-lint` covers the
  chart already.
- Apply `values-eks.yaml` once, against a real cluster. `make helm-lint` renders it and proves
  nothing else. Every value in it is a proposal.
- `KubernetesSandbox` for the Act stage, which needs the `cluster` extra. This is what keeps
  `worker.enabled: false` in `values-eks.yaml`. The worker reaches a daemon through a mounted
  socket today, which grants control of the node, and that is a laptop trade rather than a
  cluster one. `KubernetesSandbox` accepts no volume parameter, so the per run worktree mount
  has no equivalent, and that branch of `sandbox_capability()` has never run. The chart waits on
  it.

**Three notes on the compose stack itself.**

- Confirm SeaweedFS covers every S3 call the blob store makes. MinIO now gates its image
  behind a registry login, so the stack runs `chrislusf/seaweedfs:3.97` instead. A probe
  verified `create_bucket`, `put_object`, `get_object`, `list_objects_v2`, and `head_bucket`
  against boto3. Two calls in `storage/blobs.py` stay unverified: `head_object` and
  `delete_object`. Both are ordinary, so the risk is low rather than absent. A contract test
  that runs the existing `BlobStore` suite against a live container would close this, and it
  would cover DynamoDB Local in the same shape.
- Reduce the SeaweedFS start time, or stop paying it. `server -s3` runs a master, a volume
  server, a filer, and the S3 gateway, and the gateway waits about 40 seconds for the master.
  `storage-init` retries for 80 seconds to cover it. Running the four components as separate
  services may start faster, and it would make a health check possible.
- Give the worker a way to run without the host Docker socket. The socket grants control of
  the host daemon, which works against the reason the Act sandbox exists. Running
  `sodbreak worker` on the host avoids it today. A rootless daemon, or `BoxLiteSandbox`, may
  do better.

## Storage

- Verify the record store against DynamoDB Local, not only against `moto`. `moto` emulates
  the API and it does not share the engine. Two behaviors differ and the tests cannot see
  either: point-in-time recovery and tagging are both absent from DynamoDB Local, and
  `ensure()` requests neither for that reason. This check waits on the Helm chart, so it sits
  in phase 7.
- Replace the Jira lease with a conditional write on the `version` attribute.
  `put_if_unchanged` already does the work, so the queue needs the call rather than new code.
- Add a `sodbreak storage migrate` command. The payload is one JSON string attribute, so a
  model that gains a required field needs a rewrite pass over the existing records. Nothing
  needs this yet, because no record exists outside a test.
- Consider a batch write path. `put` writes one item per call, which is fine for a verdict and
  wasteful for twenty ballots. `batch_write_item` takes 25 items, and it needs retry handling
  for the unprocessed items, which is why it is not in the first build.
- Consider a TTL attribute on the ballot records. A sweep writes thousands of ballots, and the
  transcript in the blob store already holds the readable copy. DynamoDB deletes an expired
  item at no cost.

## Secret scanning

The hook blocks a commit, and `tests/test_gitleaks_config.py` proves it. Three limits remain.

- The default `aws-access-token` rule carries an entropy floor near 3. A low entropy secret
  passes it. A weak password, a short shared token, or a repeated character key all read as
  clean. The custom rules in `.gitleaks.toml` cover the named variables, and nothing covers an
  unnamed low entropy value. Consider a rule for a quoted assignment to any name holding
  `token`, `secret`, or `password`, then measure the false positive rate before enabling it.
- The word allowlist still exempts a secret whose own text holds `example`, `fake`, or one of
  the other six words, anywhere in the tree. It cannot be narrowed by path, because gitleaks
  8.30.1 ignores `condition = "AND"` in `gitleaks dir` and so a path restricted allowlist
  behaves differently per scan mode. The tighter form lists each fixture credential by value
  instead. Do that once the fixture set stops changing, or once gitleaks fixes the mode
  difference. `tests/test_gitleaks_config.py` fails if someone adds the path rule back.
- No pre-receive or server side scan exists. The hook runs on a developer machine, and
  `--no-verify` skips it. The CI job catches it on the next push, which is after the fact. A
  forge side push rule is the only control that cannot be skipped, and it waits on phase 7.

## Private configuration values

The Jira site, the project key, the JQL query, and the forge coordinates stay out of the
tracked configuration file. `config/sodbreak.local.toml` holds them, git ignores that name, and
`tests/test_config.py` fails if a value lands in the tracked file. Four limits remain.

- The guard test reads `config/sodbreak.toml` alone. A private value in another tracked file
  leaks the same way. A docs page, a target example, or a test fixture would all pass. gitleaks
  does not look for a Jira hostname either, because a hostname is not a credential. A custom
  rule for `atlassian.net`, with this repository's own `your-site` example allowlisted, would
  close that gap. Measure the false positive rate first.
- `sodbreak config show` prints every private value in full. That is correct, because the
  command exists to answer what the process resolved, and these are not secrets. It does mean
  the output is not safe to paste into an issue. The command masks a secret and says so. It
  does not mark a private value, and a `--redact-private` flag would.
- The Settings page renders the resolved configuration, so it shows the Jira site and the forge
  coordinates. The page carries no authentication, and `sodbreak serve` binds the loopback
  address by default. A deployment that publishes the dashboard publishes those values. The
  `api-authn-authz` target scores the authentication work, and that work covers this page too.
- The two `local` paths read after the two tracked paths, and nothing stops a person from
  putting a private value in `sodbreak.toml` at the repository root. That file is tracked and it
  is not in the guard test, because the repository does not ship one. Add it to the test on the
  day someone creates it.

## Targets and the golden set

Two honest limits in the phase 3 work. Both are worth fixing, and neither blocks a council.

- Align the OWASP bodies with the published 2025 prose. The ten category codes and titles
  come from the 2025 index, and `edition: "2025"` records that. The guidance bodies, the
  evidence blocks, and the rubric anchors come from general knowledge of each control rather
  than from the published text. So a body may emphasize a control the current edition
  de-emphasizes. A later pass should read each category page and align the three body
  headings against it. Until then, treat the codes as verified and the prose as my own.
- Extend the case format to a paired tree, so direction accuracy becomes measurable. A council
  judges `better`, `same`, or `worse` against a previous verdict. That needs a before tree and
  an after tree, and a case holds one tree. `expected_direction` already sits on
  `GoldenCase` for the later format, and no current case sets it. So the sweep cannot compute
  its `direction_acc` column from this set, and the column stays empty rather than wrong.
  A paired case would hold two `## Files` sections, or name a sibling case as its baseline.
- Correct the target ids in the implementation plan's verification section. The plan names
  2021-edition ids such as `owasp-a03-injection`, and the shipped library follows the 2025
  edition, where injection is `owasp-a05-injection`. So a plan command copied as written
  exits 2 with `unknown target`. The library is right and the plan text is stale.

## Councils and the experiment

Four limits come out of the phase 4 work. The first two bound what a sweep can measure today.

- Price a configured backend correctly, or report no price for it. A `[providers]` entry with
  `kind = "openai-compatible"` builds an `OpenAIChatModel`, and that model reports its system
  as `openai`. So `genai-prices` looks the model up in the OpenAI catalog. A self hosted model
  then gets priced at an OpenAI rate, or at no rate, and neither number is the cost. A sweep
  that mixes a hosted backend with a self hosted one would compare one real price against one
  invented one, which is worse than comparing nothing. Two fixes exist. Carry a cost per
  million tokens on the provider entry and use it. Or mark the verdict as unpriced and leave
  the `usd` column empty for that row.
- Add a control member axis to `shape_grid`. The grid varies the member count, the round
  count, the election strategy, the aggregator, and the model mix. It does not vary
  `control_member`, so a sweep cannot vary the one input `control_delta` measures. The column
  computes for every row and it compares nothing. A one member row also turns the control off
  by itself, because `CouncilShape` rejects a control on a council of one, so the axis needs
  that repair to stay in place.
- Replace `LocalGatherer` with a read-only harness agent, or add one beside it. The plan asks
  for `DockerContainer` plus `FileSystem(read_only=True, tools=['read_file', 'list_files',
  'grep'])` plus `PlanMode()`, with no `Coder` and no `Shell`. A glob and a grep list cannot
  follow a call into a helper, and a near miss case is exactly the case that needs that.
  `Gatherer` is a Protocol for this reason, so the swap needs no change to the session. Keep
  `LocalGatherer` as the cheap default, because a sweep across 25 cases runs it hundreds of
  times.
- Set `PYDANTIC_AI_NO_BANNER=1` around a `TestModel` run, or stop setting it and say why.
  pydantic-ai prints a banner on every `TestModel` run, and nothing in sodbreak suppresses it.
  The banner reaches the terminal during `sodbreak council run --models test`, so a reader may
  mistake it for sodbreak output. Confirm the variable name against the installed version
  before relying on it.
- Add a replay mode that reruns a logged council against a new model mix. The transcript holds
  every prompt, so a comparison needs no new model call on the old side.
- Grow the golden set from real cycles. Every verdict a human disagreed with is a candidate
  case, and a case drawn from real work generalizes better than one written to order.
- Record who labeled each golden case, and track inter-rater agreement once a second person
  labels any of them. A set with one labeler encodes one person's judgment.
- Measure council score variance directly. Run one shape against the golden set five times and
  read the spread. If that spread approaches the gap between shapes, the sweep cannot rank
  them and the rubric needs tightening first. This gates the whole experiment, so run it early.
- Try the harness `skills` extra. It would let the target library ship as agent skills rather
  than as pasted prompt text, which may score better.
- Evaluate `TrajectoryJudge` as an automatic gate before a pull request reaches a human.
  `RequireVerification` already ships. See `src/sodbreak/act/checks.py` and
  [the opinions page](docs/opinions.md). A judge answers a different question, which is
  whether the run took a sensible path rather than whether a check passed.
- Add a council cost ceiling that halts a sweep when spend passes a limit.
- Move the last instruction prose out of the code side renderers. `_scorecard_text`,
  `_work_item_text`, and `_draft_text` in `councils.meta` each carry a sentence of
  instruction, such as "These targets already pass. Do not break them." Those sentences
  belong in the prompt library, where a content hash covers them. The one line item renderers
  stay in code on purpose, because they are coupled to the model field names.
- Cover the code side prompt text in the cache key, or accept that it is not covered. The key
  folds in `prompts.library_digest()`, so a markdown edit invalidates a cached verdict. An
  edit to a renderer in `councils.member` or `councils.meta` does not. The gap closes either
  by moving the prose to the library, which the entry above asks for, or by hashing the
  renderer source. The first is the better fix.

## The Act stage and the harness

These entries record what reading the installed `pydantic-ai-harness` 0.79.0 showed. Each one
shaped `src/sodbreak/act/harness.py`, and each one needs a recheck on the next bump, because
the package is Alpha.

- Verify the Act capability list against a real docker daemon. Every Act test builds the list
  and inspects it, and no test starts a container. The `DockerContainer` bind mount through
  `docker_args=['--volume', f'{root}:/work']` is the one part with no test at all.
- Verify the `KubernetesSandbox(image=..., working_dir=...)` call. This build holds no
  `kubernetes` extra, so that line carries a `# pragma: no cover` and has never run.
- Recheck the shell command gate on every harness bump. Three facts hold today.
  `Shell.__post_init__` empties the shipped `rm` and `dd` denylist as soon as
  `allowed_commands` holds a value, and `ShellToolset` raises `ValueError` when both lists
  hold values. The gate then compares `shlex.split(command)[0]` and stops, so it reads one
  word. And a command that `shlex` cannot split returns early and runs. So
  `act.denied_operators` is the only guard against `git status; curl http://elsewhere`, and it
  is a plain substring test.
- Reconsider the operator denylist as the agent meets real work. `>` and `|` are denied, so a
  command cannot redirect output or pipe it. That is deliberate, because the shell reaches
  past `FileSystem(root_dir=...)` and a redirection writes anywhere the workspace reaches. It
  may still prove too blunt. Narrow it with evidence rather than with a guess.
- Note that `python` and `make` run whatever a file says, and the agent writes files. So the
  allowlist stops an accident and the container is the boundary. Evaluate dropping `make`.
- Evaluate an egress allowlist for the sandbox. `DockerContainer.allow_internet_access` is all
  or nothing, and Act needs PyPI but nothing else. `BoxLiteSandbox` offers a real allowlist.
- Keep `Coder` out of the capability list. `Coder` builds
  `Shell(denied_commands=[], allow_interactive=True)`, and a second `Shell` beside it does not
  restrict that. Both construct, and the model then holds two shell tools. So this module
  composes the tools itself.
- Note that `Shell(cwd=...)` is deprecated and ignored. A command starts in the workspace
  working directory, so the workspace sets it and `FileSystem(root_dir=...)` matches it.
- Note that the Act stage commits in platform code. `WorkspaceManager.commit` writes the
  message `commit_message` builds, so the `Advances:`, `Plan-Step:`, and `Jira:` trailers are
  guaranteed rather than requested. The prompt tells the model to leave its change
  uncommitted. One commit covers one Act run, so a per step commit needs the engine to call
  the executor once per step. `ActRequest.step_ids` already allows that.
- Note that `WorkspaceManager.commit` disables the target repository's git hooks, with
  `--no-verify` and `-c core.hooksPath=/dev/null`. A hook is a script inside the working tree,
  and the agent can write one. It would then run on the host rather than inside the sandbox.
- Bound the stored conversation. `BlobConversationStore` appends every entry and prunes
  nothing, so each requested turn re-sends a longer history and costs more than the one
  before. `ToolOutputLimits` bounds one message and not the count. Three options exist, and
  the right one needs a measurement first: cap the entries a turn loads, summarize the older
  entries into one, or start a new conversation after a set number of turns. Measure the
  token cost per turn on a real cycle before choosing.
- Note that `BlobConversationStore` does not implement `write_details`, so no conversation
  carries a title. The method is optional in the contract. sodbreak names a conversation by
  its cycle, and a stored title would be one more thing a save has to preserve.
- Note that a delete leaves the entries behind. One file holds every conversation in a cycle,
  so a delete cannot tell this conversation's entries from a sibling's.
  `MongoConversationStore` documents the same behavior for the same reason. A per
  conversation file would fix it and break `read_entry`, which takes an entry id and no
  conversation id.

## The loop and the worker

Five notes from the phase 5 work. Each one records a decision the plan did not name, so a
later reader does not read it as an oversight.

- Note that a blocked cycle keeps its Jira lease. A released lease would let the worker claim
  the same issue on the next poll, run the same stage, and block again on the same question.
  So a cycle that parks on a question holds its lease until a person answers, and the lease
  timeout is the only thing that frees it. Revisit this once the question queue can wake a
  worker directly.
- Note that the Observe stage scores under a `-observe` cycle id. `scoring_cycle_id` appends
  the suffix, so the Observe councils write their own records rather than overwriting the
  Improve records of the same cycle. The engine then has both scorecards to compare.
- Note that the Observe stage drops the verdict cache on a cycle that could complete a
  promotion streak. A cached verdict never counts toward a promotion, so a cached Observe
  would stall the ladder rather than advance it. `needs_fresh_scoring` holds that rule.
- Note that a `[worker]` configuration table exists and the plan named none. The plan asked
  for `sodbreak worker` and listed no settings for it, so `WorkerSettings` adds
  `poll_seconds`, `max_cycles`, `heartbeat_fraction`, and `remove_workspace`. The heartbeat
  fraction is a share of `jira.lease_seconds`, so a renewal always lands inside the lease.
- Note that `WorkspaceManager.head` carries a `# pragma: no cover` on its empty output guard.
  `git rev-parse HEAD` exits non-zero on a repository with no commit, so the error path runs
  first and the empty string branch is unreachable in practice.
- Retry a failed plan step rather than failing the whole cycle. `max_act_runs` governs the
  `result.unverified` path alone, so one malformed step still costs a cycle that delivered
  every other step. That is the second half of the failure that produced the two source
  split. The split stops a framework step reaching a documentation cycle. It does nothing
  for a step that is in scope and still impossible. The shape this probably wants: record
  the failed step id, drop it from the plan, and run the remaining steps, rather than
  rerunning the whole Act stage.
- Give the Act prompt its quality guidance on a ticket cycle. `ActStage.request` renders
  target guidance from the targets the plan steps name, so an untagged ticket cycle names
  none and the agent reads no statement of what good means. Two things cover it for now. The
  framework files its own issues, so quality work is scheduled rather than smuggled, and
  `make lint`, `make test`, and `make docs` still gate every change. The shape this probably
  wants: render the guidance for every passing target a step touches, as a "do not regress"
  section rather than a work list.
- Reach the two branch resets from a terminal. The plan for the commit discard named a
  `sodbreak work requeue --discard-commits` flag, and `sodbreak work` carries no requeue
  action at all. `refresh_from_origin` reaches no terminal either, so both flags are web
  only today. The shape this probably wants: a `requeue` action beside `start`, taking
  `--tokens`, `--refresh-from-origin`, and `--discard-commits`, calling `StoreWriter.requeue`
  so the one refusal rule covers every caller.
- Refetch once when a forced push loses its lease. `WorkspaceManager.push` builds the lease
  from the sha the mirror held at the last fetch. A mirror that fetched minutes ago can carry
  a stale sha, so a push that nobody raced still fails. The refusal is the safe answer and it
  reads as a failure a person has to diagnose. The shape this probably wants: fetch, compare
  the sha, and fail only when it moved.
- Note that `Cycle.discarded_commits` never clears. A cycle that discarded its branch and
  then blocked on a question has pushed nothing yet, so its later turn still needs the lease.
  Leaving the field set for the cycle's whole life is safe, because a lease that matches
  behaves like an ordinary push and still refuses a genuinely lost race.

## The web UI and the API

Work worth doing, then notes from the phase 6 build.

- **Done in the multi-user branch: the API write sits behind authentication, and the
  platform is multi-user and multi-project.** Every request is authenticated, every endpoint
  is authorized by default, every human write records who made it, one worker fleet serves
  every enabled project, and an owner configures a project from a page. See `docs/auth.md`
  and `docs/projects.md`. What that work left for later:
  - A per project OIDC identity. sodbreak as an issuer, with `/.well-known/openid-configuration`
    and a JWKS, and one `sub` per project, so a run can authenticate itself to an external
    service without a stored credential. The secret store covers the stored credential case
    today, and this is the one that removes the credential.
  - An audit log partition. Every write records its actor on the record it changed, and
    nothing lists those writes in one place. One `AUDIT#` partition per project, appended on
    every actor and owner write, would answer "who did what this week".
  - A DynamoDB TTL on `SESSION#` and expired `TOKEN#` records. A closed session is deleted
    and an expired one is not, so the user partition grows by one small item per login.
  - A KMS option for `SODBREAK_SECRETS_KEY`. The Fernet key reads from the environment, which
    is what every other secret does, and a cloud deployment may want the key held in KMS and
    the envelope encrypted instead.
  - Per project council shapes. `[council]` is process wide, and a project overlays its
    models and its budget but not its council shape.
  - Closing the pull request on a rejection. A rejection force pushes the reset branch and
    the pull request shows the new work, which is right for a rerun. A person who wants the
    pull request closed closes it by hand.
  - Login rate limiting. The provider owns lockout and the callback is the only local login
    path, so the gap is narrow, and a limit on `/auth/callback` would still bound a replay.
  - `Assessor` keeps a default `project_id` of `sodbreak`. The plan removed the default, and
    twenty three call sites hold the parameter already, so the default is a convenience the
    tests lean on rather than a gap in the data, but a council run with no project named
    should refuse rather than guess.
- Add a write path to the platform settings page. `/settings/` reads the resolved process
  configuration and writes nothing, while `/p/<id>/settings/` edits a project's record. The
  process half still needs the decision this project has not made: a configuration file in
  git is the record, so a page that edits one has to either write that file or hold a second
  source of truth. The project record answered that question for the project half.
- Record the path that `sodbreak serve --config PATH` read. The flag resolves the settings
  before `create_app` runs, and nothing keeps the path. So the Settings page lists the
  default candidates and says it cannot see the flag. One field on `Settings` would fix it.
- Evaluate htmx 4. `web-assets.toml` pins 2.0.11, because the templates use `hx-get`,
  `hx-trigger`, and `hx-swap`, which is the htmx 2 attribute set. htmx 4 ships an
  `htmx-2-compat` shim beside its own build, so it changed behavior this project has not read
  yet. The 2 line is current rather than abandoned, because 2.0.11 shipped after 4.0.0. Read
  the htmx 4 migration notes, then either bump the pin or record why 2 stays.
- Teach `scripts/vendor_assets.py` to write the pin it computed. It prints the `sha256` and
  the `integrity` value, and a person copies both into `web-assets.toml` by hand. A version
  bump then takes two edits rather than one, and a copy error fails the test rather than the
  build. A `--update-pin` flag that rewrites the two fields would close that gap.
- Serve a stage transcript through the API. The web UI renders one at
  `/cycles/<id>/stages/<n>/transcript`, and the API serves no twin. A client that wanted the
  account of an Act run has to read the blob store itself, so it needs the bucket name and
  the key layout. One endpoint returning the parsed events would hide both. Decide the shape
  first: raw JSON Lines is cheaper to serve, and parsed events match what the page shows.
- Give `StoreWriter.confirm_proposal` a conditional write. It reads the project record, then
  writes it back. Two people who confirm one proposal at the same moment both read the same
  record, so the second write wins. The window is small and the damage is one duplicate
  maturity change. The DynamoDB version attribute in the platform section fixes this and the
  Jira lease together.
- Note that `web/context.py` exists to break an import cycle. The views and the API blueprints
  need the reader and the writer, and `web/app.py` builds both. A blueprint that imported the
  factory would close the loop. So the factory stores its objects on `app.extensions`, and
  `context()` reads them back. It raises on an application that is not a sodbreak one, which
  turns a wiring mistake into one sentence.
- Note that the reader repeats no verdict to score mapping. `StoreReader` imports
  `scorecard_from` from the loop. A dashboard that mapped a verdict itself would hold a second
  copy of the promotion rule, and the page and the API would disagree the first time the rule
  changed.
- Note that the HTML error page handler reads `request.path`. flask-smorest registers one
  handler for every `HTTPException`, and a handler registered for a specific status code beats
  it. A plain 404 page would therefore answer the API's own 404, and a JSON client would read
  markup. `_register_error_pages` delegates to the flask-smorest handler for an API path. Keep
  that check. One test asserts each half, because the registration reads as ordinary.
- Note that the API blueprints carry an `api-` name prefix. One application holds the pages and
  the API, so the two share one blueprint namespace. flask-smorest uses the Flask blueprint
  name as the OpenAPI tag, so the tags read `api-targets` and so on.
- Note that the API blueprint modules declare `__all__ = ["blp"]`, so autodoc renders the
  module docstring and not the `MethodView` classes. Every module in this project declares
  `__all__`, and the docs build raises no warning, so the API reference describes each
  blueprint in prose. Drop the declaration on those six modules to render the view classes.
- Note that a web process imports `loop.stages`, and therefore pydantic-ai. The import arrives
  through `scorecard_from`. So the web image carries the model stack even though no page makes
  a model call. Move the scorecard mapping to `models/` to break that, which would shrink the
  web image and leave one copy of the rule.
- Note that `make dev` runs the memory backend and sets no session key. The store starts empty
  and it empties again on exit, so every page renders what a fresh install looks like. Point
  `SODBREAK_STORAGE_BACKEND` at `dynamo` to read a real store instead.
- Note why `make dev` sets no session key. A literal in the Makefile trips the
  `sodbreak-env-assignment` gitleaks rule, and the self naming word allowlist cannot exempt it.
  That rule captures the variable name as the secret, so gitleaks matches the allowlist against
  `SODBREAK_WEB_SECRET_KEY` rather than against the value. A value holding `changeme` therefore
  still fails `make secrets`. So the dev target lets the process generate a key and log its
  warning. Wrap the value half of that regex in a capture group and set `secretGroup` to it, so
  the allowlist reads the value. An assignment that only names another variable would then read
  as the reference it is. Extend `tests/test_gitleaks_config.py` with that case. Write the new
  case with a `# gitleaks:allow` comment, because a test for this rule holds the pattern the
  rule blocks.

## Compliance and reporting

- Adopt `compliance-trestle` for real OSCAL assessment results. Version 5.2.1 shipped
  2026-11-10 and IBM maintains it. It is the right destination when a target must satisfy an
  auditor rather than a developer. It is a heavy dependency for maturity level 1, so it waits.
- Refresh the OWASP targets when a new edition lands. OWASP renumbers and renames categories
  between editions, and each target file records its edition in frontmatter for that reason.

## Jira and the forges

- Give `BitbucketForge` basic authentication for Bitbucket Cloud. It sends a bearer token
  today, and a Cloud app password needs `Authorization: Basic` with the account name. A Data
  Center personal access token does work as a bearer token, so the two paths differ.
- Make `forge.kind` a `StrEnum` rather than a plain string. A typo loads without a complaint
  today, and `forge_for` raises much later. An enum would refuse it at load time, which is
  where a configuration error belongs. `sodbreak.forges.workspace.GIT_USERNAMES` and the
  `forge_for` dispatch table would then key on one type rather than on two string literals.
- Read the epic through a custom field on a board that spells it that way. `epic_queue`
  composes `parent = "<epic>"`. A company managed Jira Cloud project from before the issue
  hierarchy change, and many Data Center versions, spell the epic as `"Epic Link"` or as
  `cf[10014]` instead. On those boards the query fails with "Field 'parent' does not exist",
  and the message names no fix. Two things would cover it. A one row preflight on the first
  poll, which runs the query with `maxResults=1` and turns that error into a sentence naming
  `jira.epic` and the alternative spellings. Then a setting such as `jira.epic_field`, which
  composes the clause from the configured field name. `sodbreak worker --jql` covers such a
  board today.
- Let a model write the prose on a framework issue. `sodbreak.jira.groom.draft_for` composes
  the description from the facts the verdict already holds, and it makes no model call. That
  was the right first shape. The page stays fast, the draft costs nothing, and the preview and
  the filed issue are the same bytes. A model would earn its place on one part alone: turning
  the recommendation list into a sentence a person who did not read the rubric can act on. If
  that ever happens, keep the deterministic draft as the fallback, and store the written
  description so the preview still matches what Jira got.
- Close a framework issue when its target starts passing. Nothing closes one today. A pull
  request and a person do it, which is the honest default, because sodbreak cannot tell a
  real fix from a council that scored generously. The refile window exists for exactly that
  reason. A close would need two things before it is safe: a verdict at or above the pass
  level in two consecutive cycles, and a comment on the issue saying which cycle raised it.
  Without the second one a person reads a closed issue and cannot tell who closed it or why.
- Count the framework issues the groom never looked at. `jira.max_framework_issues` counts
  stored ticket records reading `filed`, and `GroomChannel.settle` writes a record only for a
  target that fails right now. So an open `sbstandard:` issue on a target that has since
  started passing holds a board slot and counts toward nothing. The cap then lets the epic
  carry more framework issues than it says. One query over the epic for the label prefix would
  count every one, at the cost of a second Jira call per pass. The current reading is the
  cheaper one and it is the one that undercounts.
- Say on the target page that the cap holds. `sodbreak work groom` prints a note naming it,
  and `/targets/<target-id>` does not. The page is where a person presses the button and then
  wonders why no issue appeared, so the page is where the sentence belongs.
- Move the Jira search to `/rest/api/3/search/jql`. Jira Cloud has deprecated the offset based
  `/search` endpoint, and `atlassian-python-api` still calls it. The Data Center paging path
  sodbreak uses has the longer life of the two, so this is not urgent.
- Note that the plan's verification section names `SODBREAK_REPO_URL`. The real variable is
  `SODBREAK_FORGE_REPO_URL`, because the setting is `forge.repo_url`. Use the nested name
  when you run the scratch repository check.
- Note that the `Forge` protocol holds no `clone`, `create_branch`, or `push`. The plan listed
  all three. `forges/workspace.py` owns every git operation instead, so one implementation
  covers both forges and the protocol covers the API calls alone.
- Note that `respx` cannot mock the Jira client. The plan named `respx` for the Jira calls,
  and `respx` patches `httpx` alone. `atlassian-python-api` sends its requests through
  `requests`. So the Jira tests use a `JiraApi` protocol fake for the logic, plus a recording
  `requests` transport adapter for the one path that must prove the real URL and the real
  headers. `respx` still covers both forges, because those call `httpx` directly. Revisit
  this if `atlassian-python-api` gains an `httpx` transport.
- Note that `FeedbackChannel` takes the record store first and the Jira client second, and the
  client accepts `None`. The web UI answers a question by writing the record alone, and the
  worker reads that record on its next poll. So a deployment that serves the dashboard and runs
  no worker needs no Jira token.
- Note that `@respx.mock` as a class decorator skips the class without a word. A test class
  that needs a route must take the `respx_mock: respx.MockRouter` fixture parameter instead.
  A silently skipped test reads as a passing test, so this one is worth remembering.
- Show the weekly summary in the dashboard. `SummaryChannel.weeks` already reads every week
  of one issue, oldest first, and the work detail page shows the cycle list beside it. A
  reader of the dashboard currently has to open Jira to read the prose a cycle wrote about
  itself. The page would render `IssueSummary.days()` the same way the comment does, and it
  could render the chart inline through the Mermaid directive rather than through a PNG.
- Print one summary from the command line, as `sodbreak work summary SOD-412`. It reads the
  stored record and needs no Jira token, so it is the cheapest way to check what a comment
  will say before it goes out. A `--week` flag would pick an older one.
- Declare the summary in the web API. The API exposes no summary field today, so no adapter
  and no drift test moves. A `GET /api/v1/work/<key>/summaries` would serve the same records
  the dashboard view wants, and the two should land together.
- Give the Act agent `merman-cli` in `act.allowed_commands`. The sandbox image already carries
  the binary, because `mise.toml` installs it for every image. So an agent asked to add a
  diagram to a target repository could render one and check that it parses. That is a separate
  feature from the summary chart, which the worker renders outside the sandbox.

### The planner could read a person's sibling branches

The weekly summary reads every `{prefix}{key}/*` and `{prefix}{key}-*` branch, so a person's
hand work reaches the Jira comment. The planner brief (`loop/briefing.py`) still reads the
work branch alone. A cycle that starts while a person has a fix on `sodbreak/sod-412/jane`
plans without seeing it. The brief could list the sibling branches and their commit subjects
under `## What the branch already holds`, through `WorkspaceManager.issue_commits`, and the
Act agent could be told the branch exists. Merging it is a person's call and stays out.

## Platform

- Replace the Jira lease with a DynamoDB conditional write on a version attribute. The current
  lease uses a timeout, which is correct but coarse.
- Add a target authoring command that scaffolds a new policy file with its rubric anchors.
- Teach the meta council to read the pull request review comments from the last cycle. Human
  review feedback is the highest quality signal available and the loop currently ignores it.
- Add OpenTelemetry traces across the four stages. The harness `logfire` extra gets most of
  this for one line: `logfire.instrument_pydantic_ai()`.
- Evaluate `SpendLimits` with `PostgresSpendStore` or `RedisSpendStore` once more than one
  worker runs. The in-memory store cannot see a sibling worker's spend.
- Wire `SubAgents(shared_capabilities=[permissions, handler])` and turn `delegate_task` back
  on. The current build sets `sub_agents = false`, because a sub agent bypasses `Permissions`
  without that wiring.
- Try the harness `github` extra for the pull request read path. It wraps GitHub's remote MCP
  server. Keep the `Forge` protocol for writes, because Bitbucket needs an HTTP client anyway.
  Note its own prompt injection warning: its results carry text from anyone who can open an
  issue.

## Developer experience

- Print a clean message for a bad configuration value. Every command calls
  `settings_from_args`, and a rejected value raises a `ValidationError` or a `ValueError`
  straight to the terminal. So `maturity = 99` prints a pydantic traceback, and so does a
  `[providers]` entry that names a backend nobody ships. The message inside the traceback is
  already good. A person who sees forty lines of stack does not read it. Catch both at the
  dispatcher in `cli/main.py`, print the message alone, and return `EXIT_USAGE`. Keep the
  traceback behind `--log-level DEBUG`, because a developer wants it.
- Add a `bitbucket-pipelines.yml` beside the GitHub Actions workflow. sodbreak must run
  against both forges, and only one has CI today.
- Write `make coverage` for sodbreak itself. The `coverage-gate` target activates at maturity
  3 and asks for it. `make test` already runs coverage under `--cov-fail-under`, so the new
  target is close to an alias. The Act check pre-flight finds a target by name, and it cannot
  see a floor that another target enforces.
- Write `make shellcheck` for sodbreak itself. The `lint-shell-shellcheck` target activates at
  maturity 2 and asks for it. The repository holds few shell scripts today, and `docs/_tools/mmdc`
  is Python on purpose. So decide whether sodbreak scores this one exempt or writes the target.
- Evaluate `ctlptl` with a local registry, which mise can install, for a faster inner loop
  than build-and-import.
- Add drift detection for the CloudFormation stacks. `cfn-ci-helper` does not provide it, so
  this needs a direct boto3 call.
- Consider upstream fixes to `cfn-ci-helper`. Its `--parameters` flag feeds a dictionary that
  only the single template path reads, and its error dictionary holds one slot so it loses a
  repeated problem. sodbreak routes parameters through the config file to avoid the first one.
- Make a missing API page fail the docs build. `docs/api/*.rst` is committed, and `make docs`
  runs `sphinx-build` alone. So a new module ships with no API page and nothing complains.
  Commit `ed84047` shipped two modules that way, and `make apidoc` repaired it one commit
  later. Two fixes are open. Add `make apidoc` to the per phase checklist, which relies on a
  person. Or add a CI step that runs `make apidoc` and fails on a dirty tree, which does not.
- Audit the test fixtures for a date that the real clock passes. One already failed.
  `tests/test_web_views.py` renders the seeded store, the seeded question expires one day
  after `SEEDED_NOW`, and the answer form disappeared the day the real date passed that. The
  fix freezes the clock at `SEEDED_NOW` for that module. A fixed future date in any other
  fixture holds the same trap, and it fails on a date rather than on a change. Add a CI job
  that runs the suite under a clock set a year ahead, so the next one shows up early.
- Probe `/rest/api/2/serverInfo` once, and cache the answer. `looks_like_cloud` reads the
  host against four Atlassian domains, and that is a guess. Atlassian Cloud also serves a
  site from a domain the customer owns, so the guess fails on a real deployment and
  `jira.cloud` is the repair. `GET /rest/api/2/serverInfo` reports `deploymentType` and needs
  no credential, so it is the authoritative answer. The client makes no request today,
  because a probe inside `ensure_api` would put one network round trip in front of every
  command. Two shapes work. Probe only after a 401 or a 403, and name the real product in the
  error. Or add `sodbreak config check-jira`, which probes on demand and prints the setting
  to write.
- Price a Fireworks run. `genai-prices` knows the `fireworks` provider and holds no model
  entry for it, so `price_for` returns `None` for every Fireworks model. A caller reads
  `None` as zero. The shipped `[models]` table names Fireworks for all seven roles, so
  `budget.max_cycle_usd` guards nothing today and a cost report reads zero. Three fixes
  exist. Send the model entries upstream to `genai-prices`. Or add a `[prices]` table that
  supplies a rate per model and falls back to it. Or refuse at preflight when a configured
  model carries no price and `max_cycle_usd` is set, which turns a silent zero into a
  message. A router model such as `fireworks:auto` cannot be priced at all, because the
  route changes per turn, so the third fix has to allow an opt out.
- Prove the Jira identity before the first poll. `GET /rest/api/3/search/jql` answers an
  anonymous caller with `200 {"issues":[],"isLast":true}` rather than with a 401. So a wrong
  credential and an empty queue look identical. `sodbreak worker --once` then reports
  `stopped on idle`, prints `1 polls, of which 1 claimed nothing`, and exits 0. That is the
  worst failure shape, because nothing in the output says the worker reached Jira as nobody.
  Confirmed on a real site, and the cause was a scoped API token. A scoped token
  authenticates against `api.atlassian.com/ex/jira/<cloudId>` alone, so the site host read
  every request as anonymous. Basic authentication and no authentication returned byte
  identical answers on three endpoints. Finding that took five probes, and one preflight
  would have named it in one line. `raise_for_status` cannot catch this, because no
  status above 400 ever arrives. The repair is one request. Call `/rest/api/3/myself` once
  in `ensure_api`, or once per worker start, and fail loudly when it is not 200. That
  endpoint needs authentication and no project permission, so a 200 proves the credential
  and a 401 proves it is wrong. It also separates a credential fault from a permission
  fault, because a valid credential with no browse right still answers 200 there. One round
  trip per process is a fair price for that. Note the related entry above: `serverInfo`
  answers the product question and needs no credential, so one preflight can answer both.
- Catch a broken TOML file at the dispatcher. A duplicate table raises
  `tomllib.TOMLDecodeError` inside `pydantic_settings`, and 40 lines of stack reach the
  terminal. The message at the bottom is good: `Cannot declare ('models',) twice (at line
  218, column 8)`. It names no file, and a person who sees the stack does not read that far.
  Four TOML files load, so the file name matters. The open entry above covers a pydantic
  `ValidationError` at the same seam. Widen it to `TOMLDecodeError`, and name the file the
  loader was reading.
- Reach each model endpoint once before the first council. `sodbreak llm check` reads a
  variable and builds a client. It makes no call, so it cannot see a backend that refuses
  this account. Confirmed on a real run. Fireworks returned `403 region not allowed: your
  account has US data residency, so send requests to https://us.api.fireworks.ai instead`.
  Every member of every council failed at once, and the cycle raised `AgentBuildError:
  every member of council ... failed`. The key was valid and the model existed, so every
  check reported `ready`. A region mismatch is not the only fault of this shape. A revoked
  key, a model a plan does not include, and a rate limit all pass the current check too. The
  repair is one request per distinct endpoint, not one per role. Call `GET /v1/models`, or
  the smallest documented endpoint each provider offers, and fail loudly with the body. Cache
  the result per endpoint, because seven roles behind two providers need two calls. Add
  `--probe` to `sodbreak llm check` rather than making it the default, because the current
  check reads no network and several tests rely on that.
- Test the sandbox image against the allowlist, rather than reading the Dockerfile.
  `tests/test_compose.py` asserts that every name in `act.allowed_commands` has a declared
  source: mise, the apt line, or the target repository through `uv run`. That is a static
  read, which the suite rule requires, because `make test` needs no network and no container.
  So it catches a name nobody wired and misses a tool that fails to install. The real check
  is one command: start a container from `act.container_image` and run `command -v` per
  allowed name. That needs a daemon and a built image, so it belongs behind a marker such as
  `-m container`, out of the default run and in CI next to the image build.
- Read the sandbox image in `sodbreak cycle run` too. `sodbreak worker` reads it before its
  first poll, through `sodbreak.act.sandbox.sandbox_problem`. The one cycle command does not,
  so a person who runs a cycle by hand still meets the harness `WorkspaceUnavailableError`
  and its `pull access denied` text. The same two lines would cover it. The worker came first
  because it is the path that runs unattended, and a cycle a person watches at least tells
  them something immediately.
- Pin the Debian release the apt tools come from. `git` and `make` arrive through apt in the
  `tools` stage, because mise packages neither. git has no registry entry at all, and make
  has only a conda backend and an asdf source build. So those two versions follow
  `debian:trixie-slim` rather than `mise.lock`, and a Debian point release moves them without
  a visible change here. Three fixes exist. Pin each apt package to an exact version, which
  breaks when the Debian mirror drops it. Or pin the base image by digest, which pins every
  apt package at once and needs a renovation tool to bump. Or send a git entry to the mise
  registry, which fixes it for everyone and leaves make alone.
- Build the sandbox image for both architectures, or state that it is local only. The image
  is built on the machine that runs the worker, so the architecture matches by accident
  today. A cluster worker on amd64 would start a container from an arm64 image, and the
  failure arrives as an exec format error at the first Act run. `docker buildx` with
  `--platform linux/amd64,linux/arm64` covers it, and it needs a registry to push to, which
  the deferred CloudFormation work creates.
- Let a target repository declare the tools its sandbox needs. `act.allowed_commands` and
  `mise.sandbox.toml` are both sodbreak's own configuration, so one sandbox image serves
  every repository the worker clones. A repository that runs `tox`, `npm`, or `cargo` needs
  an image sodbreak does not build. The multi-project work covers this, and the POC does not
  need it. Note the shape it probably wants: read the tool list from the target repository,
  not from sodbreak, so a new repository needs no sodbreak change.
- Scan a git ignored path on purpose, rather than exempting it by name. `.gitleaks.dir.toml`
  exempts `.envrc` from the working tree pass alone, because `.envrc` holds the real
  credentials and the pass reported nine findings on a clean tree. The exemption names one
  path, so a second git ignored secrets file needs a second entry and nobody will remember to
  add one. The shape this probably wants: build the file list in the Makefile from
  `git ls-files -co --exclude-standard` and pass those paths to `gitleaks dir`. gitleaks would
  then read what a commit can carry and nothing else, and the second config file would go away.
  The POC does not need it. Nothing here lets a secret reach a commit either way, because the
  pre-commit hook and the history pass both read `.gitleaks.toml`, which carries no `.envrc`
  exemption.
- Give the Act agent its own pod in cronjob mode. The dispatcher runs every unit of work in
  an ephemeral Job, and the Job pod is the Act sandbox boundary: `act.sandbox = local`, no
  socket, no service account token, the credentials scrubbed from the environment. That is a
  real boundary and not the strongest one, because the agent's shell still shares the pod
  with the worker process and sees the model provider keys. `act.sandbox = "kubernetes"`
  would claim a pod from a `kubernetes-sigs/agent-sandbox` warm pool through
  `pydantic-ai-harness`'s `KubernetesSandbox` and keep the credentials in the Job container.
  It needs the agent-sandbox controller and a `SandboxWarmPool` in the chart, the `cluster`
  extra in the image, and a way to get the worktree into the sandbox pod, because the harness
  accepts no volume mount: clone inside it, diff back. That is its own plan. See
  `docs/dispatch.md`.
