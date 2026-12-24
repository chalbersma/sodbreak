# Councils

A council scores one project against one target. It produces one verdict, and it logs every
ballot and every discussion turn that led there.

This page says how the parts fit. [Concepts](concepts.md) says why they work this way, and
[the council experiment](experiment.md) says how a sweep compares one shape against another.

## The module map

Read the modules in this order. Each one does one job.

`councils.evidence`
: Gathers what the council reads, and hashes it. No council shape can beat its input, so
  read this module first when a verdict looks wrong.

`councils.prompts`
: Loads the prompt library. Every council instruction is a markdown file, not a Python
  string.

`councils.member`
: Holds one seat, its persona, and every prompt the seat sends.

`councils.cache`
: Builds the key the verdict cache compares.

`councils.session`
: Runs the six step protocol and records it.

`councils.aggregate`
: Turns the ballots into one recorded level, and measures the disagreement.

`councils.election`
: Picks the member that writes the rationale.

`councils.assessment`
: Runs one council against one target, with the verdict cache and the stores.

`councils.meta`
: Runs the one council per cycle that writes the next plan.

`councils.sweep`
: Runs a grid of shapes against the labeled golden set.

## The evidence pack

Each target file declares the evidence it needs. See [targets](targets.md) for the format.

```yaml
evidence:
  globs: ["src/**/api/*.py"]
  greps: ["@blp.route", "login_required"]
  commands: ["uv run pytest --cov --cov-report=json"]
```

`LocalGatherer` reads the disk with those globs and greps. It runs no model and opens no
socket, so a full sweep across the golden set costs nothing and finishes in seconds.
`Gatherer` is a Protocol, so a project can supply a different one.

Two properties carry the weight, and both have tests.

One pack per council
: Every member reads the identical pack. If each member gathered its own evidence, a score
  difference could come from different evidence rather than different judgment. The
  experiment would then measure the wrong thing.

The pack is content addressed
: `EvidencePack.digest()` hashes the target id, the file contents, and the command output.
  Every list inside a pack is sorted, so two runs over one unchanged tree produce one hash.
  The verdict cache folds that hash into its key.

:::{admonition} A declared command stays off by default
:class: warning

`LocalGatherer` runs a declared command only when the caller passes `allow_commands=True`.
A target file is data. Running a string from a data file is how a policy library becomes an
execution vector. An unattended run also has to stay deterministic, which a command that
reaches the network is not.

A skipped command goes into the pack with its reason, so a reader sees the gap rather than
guessing at it.
:::

The gatherer also caps what one pack holds: the bytes per file, the file count, and the grep
hit count. Each cap writes a note into the pack when it bites. A truncated file is visible
to the council rather than silent.

## The members

`build_members` fills one seat per member from the shape. The model mix cycles to fill the
member count, so a three member council with a five role mix uses the first three roles.

Each seat gets an id of `m1`, `m2`, and so on. Each seat reads a persona chosen by the part
of the role name after the last dot. So `councilor.deep` and `planner.deep` share one
persona text. An unknown suffix falls back to the shared text, which lets a project add a
role name without editing the module.

The persona text comes from the prompt library. A directory named `persona.deep` holds the
`deep` persona, and a directory named `persona` holds the shared text every persona reads
through a `{common}` placeholder. Adding a persona therefore means adding a directory. See
the next section.

The control member is the last seat. It votes in round one and never sees the discussion. Its
final ballot then shows what the discussion was worth, and it costs no extra call. A five
member council over two rounds therefore writes five round one ballots and four round two
ballots, not ten.

## The prompt library

Every instruction a member reads is a markdown file under
`src/sodbreak/councils/prompt_library/`. One directory is one prompt type, and the directory
name **is** the prompt type.

```
prompt_library/
└── <prompt_type>/
    └── prompt.md      # the instruction text, with {placeholders}
```

`councils.prompts` reads the directory. `load_prompt(name)` returns the text.
`render(name, **values)` fills the placeholders. Both cache, so an edit needs a process
restart.

Three reasons the text sits in a file rather than in a string literal.

1. A person rewords a persona without touching Python. The council wording is the thing the
   experiment varies most, and a diff of one markdown file reads better than a diff of a
   string literal.
2. The text gets a content hash. `library_digest()` covers every file, and the verdict cache
   key folds it in. So a persona edit invalidates a cached verdict.
3. The prompt and the output model stay apart. pydantic-ai validates every reply against a
   pydantic model in code, so no schema file sits beside the prompt and nothing drifts.

Adding a type needs no registration. `prompt_names()` discovers a type by its directory, so
a new directory is the whole change. `prompt_library/README.md` lists every shipped type and
names what reads it.

One thing stays in code. A one line item renderer sits beside the model that supplies its
fields, because the line is coupled to the field names. The library holds the instruction
prose a person would reword.

:::{admonition} A persona edit changes the measurement
:class: warning

An edit changes what the council is. It invalidates the cached verdicts, and it makes an
older sweep result a different experiment. Rerun the sweep before you compare its numbers to
an older table.
:::

## The protocol

```{plantuml} diags/council-protocol.puml
```

1. **Brief.** Every member reads one evidence pack and the target guidance.
2. **Round one.** Each member writes a ballot alone. No member sees another ballot.
3. **Later rounds.** Each member reads the other ballots with the author names removed. A
   member may revise its level, and a revision needs a reason. The control member skips this
   step.
4. **Election.** The members nominate a president, unless the strategy holds no vote.
5. **Verdict.** The president writes the rationale, the recommendations, and the citations.
6. **Aggregation.** The aggregator sets the recorded level. Every ballot the verdict did not
   adopt becomes a logged dissent.

A member that produces no ballot does not stop the council. The failure goes into
`CouncilOutcome.failures` and the command prints it, because a silent failure would read as a
smaller council.

### The transcript

One council writes one JSON Lines file. One line is one event, with a type, a timestamp, a
member id, a round, and a payload. The event types are `brief`, `ballot`, `discussion`,
`revision`, `nomination`, `election`, `verdict`, and `dissent`.

One line per event keeps the file appendable while a council runs, so a web view can stream
it. The record in the record store holds the blob key, so a dashboard lists a run without
reading a transcript.

## The election strategies

`election` in the shape picks one. All four produce an `ElectionResult` with a reason a
transcript reader can check.

| Strategy | How it picks | Holds a vote |
| --- | --- | --- |
| `plurality` | The most nominations. Ties break on confidence, then on member id. | Yes |
| `median_ballot` | The member closest to the median level. | No |
| `highest_confidence` | The highest confidence on the final ballot. | No |
| `rotating` | The next seat in order, by a rotation counter. | No |

Only `plurality` costs an extra model call per member, because only `plurality` asks the
members to vote. `rotating` exists as a control: it removes every judgment from the choice,
so a sweep can measure what electing on merit is worth.

A member whose ballot failed is not eligible. An election with no eligible member raises
`NoEligibleMemberError` rather than electing nobody.

## The aggregators

`aggregator` in the shape picks one.

`median`
: The recorded level is the median of the final round ballots. A president is one sample,
  and a median is robust to one outlier.

`president`
: The recorded level is the president's final level. A plan is prose, so the meta council
  uses this one. See [why the recorded score is the median](concepts.md).

Both aggregators record both numbers. `council_score` holds the derived 0 to 100 score for
the recorded level, and `president_score` sits beside it. So a sweep measures both without
rerunning a council.

Three disagreement measures land on every verdict.

`spread_r1`
: The spread of the round one ballots, before any member sees another ballot. This is the
  honest signal.

`spread_final`
: The spread after the discussion. A large gap to `spread_r1` means the discussion moved
  people a long way, and `Verdict.discussion_moved_people()` reports that.

`control_delta`
: The control member's level, less the final level. It reads `None` when the shape turns the
  control off.

## The verdict cache

At maturity 10 roughly thirty targets are active. Thirty targets times five members times
two rounds is three hundred calls for one Improve stage, and Observe repeats it. Most of
those calls re-decide something that did not change.

So the assessor compares a cache key to the key on the last recorded verdict. On a match it
copies the verdict forward and marks it `cached`. A cycle that touches three files then runs
three or four councils instead of thirty.

### What the key covers

The question a skip answers is "would this council reach the same judgment again?". The
evidence digest alone cannot answer it, so `councils.cache` keys on four things.

1. **The evidence.** `EvidencePack.digest()` supplies it.
2. **The prompt text.** `prompts.library_digest()` supplies it. A reworded persona is a
   different member, so a prompt edit runs the council again.
3. **The model behind each seat.** A mix of three fast models is a different council from a
   mix of three deep ones. Seat order counts, because the control member holds the last seat.
4. **The council shape.** The member count, the round count, the election strategy, the
   aggregator, and the control member all change what comes out.

Two shape fields stay out of the key on purpose. `cache_verdicts` says whether to read the
cache at all, so folding it in would make every verdict written with the cache off
unreachable. `pass_level` turns a level into a pass, and the copy path recomputes the status
on every hit.

`Verdict.evidence_hash` stays as it was, because `sodbreak cycle report --format sarif`
publishes it as a fingerprint and a tool outside this project reads it.

### Three rules keep this honest

1. A cached verdict never counts toward a promotion streak.
   `Verdict.counts_toward_promotion()` enforces it, so a promotion always rests on a fresh
   judgment.
2. `--no-cache` forces a full run. The sweep always passes it.
3. A verdict carrying no cache key misses. A verdict recorded before the key shipped carries
   one, and one extra council run beats a stale judgment.

A recorded verdict the current model rejects also returns `None`, which makes the council run
again. That is the safe direction, because a stale schema must not become a stale score.

## The meta council

One meta council runs per cycle, not one per target. It reads the scorecard and the Jira
issue, and it writes the next plan.

The protocol matches an assessment council, with drafts in place of ballots. Each member
drafts a plan as structured output. The members then read the other drafts and revise. The
president merges the drafts into one plan.

`to_plan` repairs what it can rather than rejecting a whole plan over one bad field. It drops
a step naming a target that does not exist, and it records every repair in `MetaOutcome.notes`.
A plan the council could not produce is worse than a plan with one step removed.

## Roles, not models

`llm.registry.ModelRegistry` maps a role name to a pydantic-ai model string. The council code
names a role and never a model, so the `[models]` table in the configuration swaps the whole
mix from one place. That is what makes a sweep cheap to run.

`ModelRegistry.for_testing` answers every role with a pydantic-ai `TestModel`. It needs no
key and opens no socket. The `--models test` flag selects it.

:::{admonition} TestModel answers with the lowest valid value
:class: note

`TestModel` returns a valid structured response, not a considered one. It picks the lowest
valid value for every field, so every verdict lands at level 1 with an empty rationale.

The numbers from a test run therefore carry no meaning. The useful assertion is that every
column computes and every record lands.
:::

## Run one council

```console
$ sodbreak council run --target owasp-a05-injection --models test --members 5 --rounds 2
```

The command prints the ballot table, the election, the verdict, and the blob keys. Add
`--store` to write the records and the transcript, `--format json` to print the verdict alone,
and `--strict` to exit 3 when the status is not a pass.

```console
$ sodbreak council sweep --members 3,5,7 --aggregator median,president --models test
```

The sweep runs each shape in the grid against the golden set and prints one row per shape.
See [the council experiment](experiment.md) for the columns and the review gate.

Every flag is on the [command line page](cli.md).

## Where the records land

| Partition | Sort key | Holds |
| --- | --- | --- |
| `COUNCIL#<council_id>` | `BALLOT#<round>#<member>` | One ballot |
| `COUNCIL#<council_id>` | `META` | The run record |
| `PROJECT#<id>` | `TARGET#<target_id>` | The target state and the last verdict |

The council id is deterministic, so a rerun of one cycle overwrites its own records rather
than adding a second set. A standalone run uses `standalone` in place of the cycle id. A
non-default shape name joins the id, because a sweep runs many shapes against one target and
each needs its own transcript. See [storage](storage.md) for the full key design.
