"""Jira: the work queue in front of the loop, and the question queue beside it.

:mod:`sodbreak.jira.client` wraps ``atlassian-python-api`` and maps one issue onto one
:class:`~sodbreak.models.work.WorkItem`. :mod:`sodbreak.jira.queue` adds the lease that
stops two workers from claiming one issue. :mod:`sodbreak.jira.feedback` carries a question
to a person and reads the answer back.

The queue is a filter over an existing board rather than a board of its own. So the JQL
query is configuration, and sodbreak writes no Jira status. A board owner keeps control of
what "ready" means.

Every text field that arrives from Jira is untrusted input. Anyone who can comment on an
issue can write into it, and that text reaches a model prompt. The defense sits in the Act
stage, behind ``PromptInjectionDefender`` and inside a container sandbox. This package does
not sanitize, because a sanitizer that a prompt can talk past is worse than none: it reads
like a boundary and is not one.
"""

from __future__ import annotations

from sodbreak.jira.client import (
    FIELDS,
    JiraApi,
    JiraAuthError,
    JiraClient,
    JiraError,
    JiraNotFoundError,
    looks_like_cloud,
    plain_text,
)
from sodbreak.jira.feedback import DENIAL, FeedbackChannel, answer_pattern, marker_for
from sodbreak.jira.queue import WorkQueue, worker_id

__all__ = [
    "DENIAL",
    "FIELDS",
    "FeedbackChannel",
    "JiraApi",
    "JiraAuthError",
    "JiraClient",
    "JiraError",
    "JiraNotFoundError",
    "WorkQueue",
    "answer_pattern",
    "looks_like_cloud",
    "marker_for",
    "plain_text",
    "worker_id",
]
