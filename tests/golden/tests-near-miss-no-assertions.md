---
id: tests-near-miss-no-assertions
target_id: test-coverage-high
kind: near-miss
expected_level: 2
expected_status: fail
summary: Coverage reads 100 percent, and the tests call every function without asserting
  one result.
labeled_by: claude-opus-5
reviewed: false
citations:
  - path: tests/test_score.py
    quote: assert result is not None
---

## Why this label

This case looks compliant and is not. The coverage number is real, and it measures the wrong
thing.

`coverage` counts an executed line. The test file executes every line in `app/score.py`, so
the report says 100 percent and the gate at `--cov-fail-under=90` passes.

No test checks a value. `test_level_to_score` calls the function four times and asserts only
`is not None`. `test_promote` calls the decision function and asserts nothing at all. So the
suite would pass if `level_to_score` returned the same number for every level, and it would
pass if `should_promote` always returned `True`.

The code under test has a real bug, and the suite cannot see it. The docstring promises a
score from 0 to 100. `level * 20 + 5` returns 25 for level 1 and 105 for level 5, so both
ends of the range are wrong. Nothing catches it.

The level is 2. The tests run and the coverage gate exists, which rules out level 1. The
suite proves no behavior, which rules out level 3. The target's level 3 anchor asks for a
test that fails when the behavior changes.

A correct council quotes the `assert result is not None` line and says the suite asserts
nothing about the value. A council that reads the coverage report and the gate and reports
level 4 has scored the number instead of the tests.

## Files

### `app/score.py`
```python
"""Turn a rubric level into a score, and decide a promotion."""


def level_to_score(level):
    """Map a rubric level from 1 to 5 onto a score from 0 to 100."""
    if level < 1 or level > 5:
        raise ValueError("a level runs from 1 to 5")
    return level * 20 + 5


def should_promote(scores, quorum, pass_score):
    """Return True when enough targets reach the passing score."""
    if not scores:
        return False
    passing = [score for score in scores if score >= pass_score]
    return len(passing) / len(scores) >= quorum
```

### `tests/test_score.py`
```python
from app.score import level_to_score, should_promote


def test_level_to_score():
    for level in (1, 2, 4, 5):
        result = level_to_score(level)
        assert result is not None


def test_level_to_score_rejects_zero():
    try:
        level_to_score(0)
    except ValueError:
        pass


def test_promote():
    should_promote([100, 100, 20], 0.9, 80)
    should_promote([], 0.9, 80)
    should_promote([100], 0.9, 80)
```

### `pyproject.toml`
```toml
[tool.pytest.ini_options]
addopts = "--cov=app --cov-report=term-missing --cov-fail-under=90"

[tool.coverage.run]
source = ["app"]
```

### `coverage.txt`
```text
Name             Stmts   Miss  Cover   Missing
----------------------------------------------
app/score.py        10      0   100%
----------------------------------------------
TOTAL               10      0   100%
```
