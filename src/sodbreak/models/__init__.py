"""The sodbreak domain models.

Every model here is a pydantic model. pydantic-ai needs pydantic models for structured
output, and the storage layer serializes them, so one model type serves both.

The modules split by subject.

:mod:`sodbreak.models.target`
    A target, which is one markdown policy file with YAML frontmatter.
:mod:`sodbreak.models.score`
    A rubric level, a compliance status, and a scorecard.
:mod:`sodbreak.models.council`
    A ballot, a verdict, and one transcript event.
:mod:`sodbreak.models.plan`
    A plan and one plan step, which the meta council writes.
:mod:`sodbreak.models.cycle`
    One cycle of Improve, Plan, Act, and Observe.
:mod:`sodbreak.models.work`
    A Jira issue, a lease, and a question for a human.

One naming note. The word ``status`` means two things in the source material, so this
package uses two names. :class:`~sodbreak.models.target.TargetStatus` is the lifecycle of a
policy file, with the values ``Draft``, ``Enforced``, and ``Retired``, and it maps straight
onto the ``status`` frontmatter key. :class:`~sodbreak.models.score.ComplianceStatus` is the
result of scoring, with the values ``pass``, ``fail``, and ``exempt``.
"""

from __future__ import annotations
