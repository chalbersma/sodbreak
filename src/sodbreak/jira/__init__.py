"""Jira: the work queue in front of the loop, and the question queue beside it.

:mod:`sodbreak.jira.client` wraps ``atlassian-python-api`` and maps one issue onto one
:class:`~sodbreak.models.work.WorkItem`. :mod:`sodbreak.jira.queue` adds the lease that
stops two workers from claiming one issue. :mod:`sodbreak.jira.feedback` carries a question
to a person and reads the answer back.

:mod:`sodbreak.jira.queries` composes the queue. A project owns one Jira project and one
epic, and every unfinished issue under that epic is work. So the query is derived rather
than configured, and the epic is the whole gate on what the agent touches. sodbreak writes
no Jira status, so a board owner keeps control of what finished means.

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
    JiraUnavailableError,
    looks_like_cloud,
    plain_text,
)
from sodbreak.jira.feedback import DENIAL, FeedbackChannel, answer_pattern, marker_for
from sodbreak.jira.queries import (
    FRAMEWORK_LABEL_PREFIX,
    epic_queue,
    framework_label,
    label_query,
    target_of,
    target_slugs,
)
from sodbreak.jira.queue import WorkQueue, worker_id

__all__ = [
    "DENIAL",
    "FIELDS",
    "FRAMEWORK_LABEL_PREFIX",
    "FeedbackChannel",
    "JiraApi",
    "JiraAuthError",
    "JiraClient",
    "JiraError",
    "JiraNotFoundError",
    "JiraUnavailableError",
    "WorkQueue",
    "answer_pattern",
    "epic_queue",
    "framework_label",
    "label_query",
    "looks_like_cloud",
    "marker_for",
    "plain_text",
    "target_of",
    "target_slugs",
    "worker_id",
]
