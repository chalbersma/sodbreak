# Possible todos

Work that is worth doing and is not in the current build. Each entry says what to do and why,
so a later reader can judge it without reconstructing the reasoning.

Nothing here is a commitment. Delete an entry that stops making sense.

## Where the build stopped

The first scaffold covers phases 1 through 6 of the implementation plan. Phase 7 is absent on
purpose, so these four pieces do not exist yet.

- `docker/Dockerfile`. Two stages. Builder on `ghcr.io/astral-sh/uv:0.13-python3.14-trixie-slim`,
  runtime on `python:3.14-slim-trixie`. Install in two steps, with a cache mount, so a source
  change does not rebuild the whole dependency tree. A third `docs` stage loads
  `mise.docs.toml` alone and adds graphviz through apt.
- `deploy/helm/sodbreak/`. One chart, with `aws.mode: local|cloud` as the only switch. The
  local path deploys DynamoDB Local and MinIO and sets `AWS_ENDPOINT_URL_DYNAMODB` and
  `AWS_ENDPOINT_URL_S3`. The cloud path sets neither and annotates the ServiceAccount for EKS
  Pod Identity. There is no compose file on purpose: the chart is the only stack definition.
- `deploy/cloudformation/`. A bootstrap stack a human owns, and a deployment stack the CI
  pipeline owns. The deployment stack takes `HostedZoneId` and `Fqdn` as required parameters.
- `scripts/deploy.py`. Calls `deploy_cf -s <name>` once per stack, in sequence, because
  `cfn-ci-helper` does not order stacks.

Two Makefile targets wait on the chart: `make cluster-up` and `make deploy-local`, wrapping
k3d. Two pre-commit hooks wait on those directories too: `cfn-lint` on the templates and
`helm lint` on the chart.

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
- Evaluate `TrajectoryJudge` and `RequireVerification` as an automatic gate before a pull
  request reaches a human.
- Add a council cost ceiling that halts a sweep when spend passes a limit.

## Compliance and reporting

- Adopt `compliance-trestle` for real OSCAL assessment results. Version 5.2.1 shipped
  2026-11-10 and IBM maintains it. It is the right destination when a target must satisfy an
  auditor rather than a developer. It is a heavy dependency for maturity level 1, so it waits.
- Refresh the OWASP targets when a new edition lands. OWASP renumbers and renames categories
  between editions, and each target file records its edition in frontmatter for that reason.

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
- Evaluate `BoxLiteSandbox`. It is a micro-VM and it offers an egress allowlist, which
  `DockerContainer` does not.
- Try the harness `github` extra for the pull request read path. It wraps GitHub's remote MCP
  server. Keep the `Forge` protocol for writes, because Bitbucket needs an HTTP client anyway.
  Note its own prompt injection warning: its results carry text from anyone who can open an
  issue.

## Developer experience

- Add a `bitbucket-pipelines.yml` beside the GitHub Actions workflow. sodbreak must run
  against both forges, and only one has CI today.
- Evaluate `ctlptl` with a local registry, which mise can install, for a faster inner loop
  than build-and-import.
- Add drift detection for the CloudFormation stacks. `cfn-ci-helper` does not provide it, so
  this needs a direct boto3 call.
- Consider upstream fixes to `cfn-ci-helper`. Its `--parameters` flag feeds a dictionary that
  only the single template path reads, and its error dictionary holds one slot so it loses a
  repeated problem. sodbreak routes parameters through the config file to avoid the first one.
