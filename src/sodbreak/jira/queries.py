"""The queries sodbreak composes, and the label that binds an issue to a target.

A cycle has two possible reasons to exist. A person filed a Jira issue, or the maturity
framework says a target fails. Both reasons reach the worker as a Jira issue, so one queue
serves both. This module composes that queue.

**The queue is one epic.** A project holds one Jira project and one epic, and every issue
under that epic is work for sodbreak. So the query is derived rather than configured. A
hand written query is still available through ``sodbreak worker --jql``, because a board
that spells the epic link a different way needs one.

**The label is the binding.** A Jira label of ``sbstandard:<target_id>`` says the issue
advances that target. A target id already matches the slug shape, so no mapping table sits
between the two. A person writes the label by hand on their own ticket, and the groom
writes it on an issue it files. Neither one needs a lookup.

Every function here is pure. A test reads the composed query with no Jira, no credential,
and no private value.

**A label also says what kind of work an issue is.** Those labels carry the ``sb:`` prefix
rather than ``sbstandard:``, because none of them names a target. They live in
:mod:`sodbreak.models.work` beside the model that reads them, next to
:class:`~sodbreak.models.work.WorkKind`, because this package imports that module and not the
other way around.

:var FRAMEWORK_LABEL_PREFIX: What marks a label as a target binding.
"""

from __future__ import annotations

import re

from sodbreak.models.target import TARGET_ID_PATTERN

__all__ = [
    "FRAMEWORK_LABEL_PREFIX",
    "active_sprint_query",
    "epic_queue",
    "framework_label",
    "label_query",
    "target_of",
    "target_slugs",
]

#: What marks a Jira label as a target binding. The rest of the label is the target id.
FRAMEWORK_LABEL_PREFIX = "sbstandard:"

#: The shape a target id takes. This is the pattern :class:`~sodbreak.models.target.Target`
#: validates its own id against, compiled once. A second copy of the expression would drift,
#: and a label that passed here and failed the model would read as a missing target.
_SLUG = re.compile(TARGET_ID_PATTERN)


def framework_label(target_id: str) -> str:
    """Return the Jira label that binds an issue to one target.

    :param target_id: The target id, such as ``owasp-a05-injection``.
    :returns: The label, such as ``sbstandard:owasp-a05-injection``.
    """
    return f"{FRAMEWORK_LABEL_PREFIX}{target_id}"


def target_of(label: str) -> str:
    """Read the target id out of one Jira label.

    A label that is not a target binding returns an empty string rather than raising. Every
    issue carries labels for other reasons, and the caller reads a whole list.

    The slug test matters. Anyone who can edit an issue writes a label, and the id reaches
    a registry lookup and a stage record. A label such as ``sbstandard:../../etc`` has to
    fail here rather than later.

    :param label: One label from an issue.
    :returns: The target id, or an empty string.
    """
    if not label.startswith(FRAMEWORK_LABEL_PREFIX):
        return ""
    slug = label[len(FRAMEWORK_LABEL_PREFIX) :]
    return slug if _SLUG.match(slug) else ""


def target_slugs(labels: list[str]) -> list[str]:
    """Read every target id out of one issue's labels.

    :param labels: The labels the issue carries.
    :returns: The target ids, in the order the labels arrived. A label that binds nothing
        drops.
    """
    found = [target_of(label) for label in labels]
    return [slug for slug in found if slug]


def epic_queue(epic: str) -> str:
    """Compose the work queue for one epic.

    Two parts carry a decision each.

    **``statusCategory != Done`` rather than ``resolution IS EMPTY``.** A workflow can close
    an issue without setting a resolution, and that issue then matches a resolution test
    forever. Every Jira project maps every status into exactly one of three built in
    categories, and a person can rename a status but not a category. So the category answers
    the real question, which is whether anyone still expects work on the issue. A reopened
    issue returns to the queue, which is correct.

    **The order is the priority rule.** :meth:`~sodbreak.jira.queue.WorkQueue.next_item`
    takes the first claimable issue of the first page, so ``ORDER BY`` decides what runs
    next.

    The key is quoted, because a Jira key is free text and a reserved word would otherwise
    break the parse.

    :param epic: The epic key, such as ``ABC-12``.
    :returns: The query. An empty epic returns an empty string, and the caller reports it.
    """
    if not epic:
        return ""
    return f'parent = "{epic}" AND statusCategory != Done ORDER BY priority DESC, created ASC'


def active_sprint_query(epic: str) -> str:
    """Compose the query that names every issue in an open sprint.

    Sprint membership is a per instance custom field, and its id differs between boards. So
    this asks Jira for the answer instead of reading the field. ``openSprints()`` is a built
    in JQL function, it works the same on Cloud and on Data Center, and it needs no field
    discovery call.

    What it gives up is the sprint name. A board can hold more than one open sprint, and this
    query cannot say which one an issue belongs to. The Work Queue page filters rather than
    labels, so a boolean is the whole answer it needs.

    There is no status clause and no ordering. This query answers membership, and
    :func:`epic_queue` has already decided what is open and in what order.

    :param epic: The epic key, such as ``ABC-12``.
    :returns: The query. An empty epic returns an empty string.
    """
    if not epic:
        return ""
    return f'parent = "{epic}" AND sprint in openSprints()'


def label_query(epic: str, label: str) -> str:
    """Compose the duplicate check for one target.

    This carries no status clause on purpose. The groom needs the closed issue as well as
    the open one, because a closed issue holds a refile window open. One query then covers
    a hand written ticket, a create whose answer was lost, and that window.

    :param epic: The epic key, such as ``ABC-12``.
    :param label: The label to look for, from :func:`framework_label`.
    :returns: The query. An empty epic returns an empty string.
    """
    if not epic:
        return ""
    return f'parent = "{epic}" AND labels = "{label}" ORDER BY created DESC'
