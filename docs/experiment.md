# The council experiment

sodbreak exists to answer one question. How many bots, with which models, and how much
discussion, produce a reliable judgment about code?

This page says how the project answers that, and why the obvious approach does not work.

## The obvious approach does not work

A sweep that compares council shapes against each other measures three things. Agreement.
Cost. Speed.

It cannot measure accuracy, because nothing in the system knows the right answer. Five
members agreeing on a wrong score looks identical to five members agreeing on a right one. So
"what is the right number of bots" stays unanswerable no matter how many sweeps run.

## The golden set

A labeled fixture set supplies the missing ground truth. It lives in `tests/golden/`, it holds
roughly 25 cases, and a person writes each one. Each case is a small repository tree, a target
id, and the correct answer.

The cases fall into three groups, and each group earns its place.

Clean cases
: The repository genuinely meets the target. The expected level is high. These catch a
  council that calls everything broken.

Planted violations
: The repository breaks the target in one specific, known way. A missing authentication
  decorator. A formatted SQL string. A committed `.env` file. The expected level is low, and
  the case records the exact line a correct council should cite.

Near misses
: The repository looks compliant and is not, or looks broken and is fine. A parameterized
  query built through an unsafe helper. A test file with high coverage and no assertions.
  These separate a council that reads code from one that matches vocabulary.

A planted violation buys something stronger than a score comparison. It buys citation
accuracy. A council that reaches the right level for the wrong reason is not working, and only
a labeled case can reveal that.

## The review gate

Every case carries two fields.

```yaml
labeled_by: claude-opus-5
reviewed: false
```

While any case holds `reviewed: false`, `sodbreak council sweep` prints its table with a
banner naming the unreviewed count, and it writes no result file. This stops an unreviewed
label from quietly becoming the benchmark.

Set `golden.require_reviewed = false` to turn the gate off. Do that for a smoke test, not for
a result you intend to act on.

## What a sweep reports

| Column | Meaning |
| --- | --- |
| `level_mae` | Mean absolute error against the labeled level. The headline number. |
| `direction_acc` | How often `better`, `same`, or `worse` matched the label. |
| `citation_acc` | On a planted violation, how often the council cited the right line. |
| `false_pass` | Clean looking but broken cases the council passed. |
| `spread_r1` | Round one spread, before any discussion. |
| `spread_final` | Spread after the discussion. |
| `control_delta` | How far the discussion moved people, from the control member. |
| `usd` | Cost per council. |
| `seconds` | Wall time per council. |

`false_pass` gets its own column because the two errors are not symmetric. Calling good code
bad wastes a cycle. Calling bad code good ships a vulnerability.

Now the question has an answer. A shape that costs three times more and moves `level_mae` by
two points is not worth it, and the table says so in a line you can show someone.

## Run it

```console
$ sodbreak council sweep --members 3,5,7 --aggregator median,president --models test
$ sodbreak council sweep --members 3,5,7 --aggregator median,president
```

The first form uses `TestModel` and makes no network call, so it runs in CI as a smoke test.
Under `TestModel` the numbers carry no meaning, and the only useful assertion is that every
column computes.

The second form uses the configured models and costs money. That run produces the first real
result this project has.

## Measure the noise first

Run one shape against the golden set five times and read the variance.

If that variance approaches the gap between shapes, the sweep cannot rank them. Tighten the
rubric anchors before doing any other work, because nothing downstream can beat a noisy
measure. This check gates the whole experiment, so run it early.

## The honest limits

Twenty five hand labeled cases encode one person's judgment. They cannot represent every
repository, and a council tuned to them may not generalize.

So treat the set as a regression suite rather than a benchmark. Add cases from real cycles
where a human disagreed with a verdict, because a case drawn from real work generalizes
better than one written to order. Record who labeled each case.
