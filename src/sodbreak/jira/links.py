"""What one planning errand files, and how it joins a child back to its source.

Everything in here is pure. A planning run decides what to file and this module composes
the two payloads Jira takes for it, so the composition tests with no board and no network.
:class:`~sodbreak.jira.client.JiraClient` makes the calls.

Two payloads, because filing a linked issue is two requests. ``POST /issue`` creates the
child and ``POST /issueLink`` joins it. Jira offers no way to do both at once, so a run can
land a child with no link, and :class:`~sodbreak.loop.errands.PlanningRun` treats that as a
partial success rather than a failure. The child is the work. The link is the trail.

**The link direction.** ``POST /rest/api/2/issueLink`` reads
``outwardIssue <outward description> inwardIssue``. Atlassian's own example sends
``type=Duplicate``, ``inwardIssue=HSP-1``, ``outwardIssue=MKY-1`` and says the result is
"MKY-1 duplicates HSP-1". So a source that causes a child sends the source as the outward
issue and the child as the inward one. :func:`causes_link` puts the two arguments in that
order and names them for the relationship rather than for the field, because the field names
are the part a reader gets wrong.

**The link type name is configuration.** No link type name is universal. Jira Service
Management ships ``Problem/Incident`` with the outward description ``causes``, and plenty of
sites hold a type named ``Causes`` instead. An administrator renames either. So
``jira.causes_link_type`` names it and this module hardcodes nothing. Only the type name
reaches the API. The ``causes`` and ``is caused by`` descriptions belong to the type, and
Jira renders them itself, so no payload carries them.

**A child carries a label of its own.** :func:`plan_label` builds it from the source issue
key. The label is how a person finds every child one planning issue produced, including the
ones whose link failed, and it is what a later run reads to see that the work is already
filed.

:var PLAN_LABEL_PREFIX: What marks a label as a planning child binding.
"""

from __future__ import annotations

from typing import Any

from pydantic import BaseModel, ConfigDict, Field

__all__ = [
    "PLAN_LABEL_PREFIX",
    "LinkDraft",
    "PlanningDraft",
    "causes_link",
    "child_draft",
    "plan_label",
    "source_of",
]

#: What marks a Jira label as a planning child binding. The rest of the label is the key of
#: the issue that caused it.
PLAN_LABEL_PREFIX = "sbplan:"


def plan_label(issue_key: str) -> str:
    """Build the label every child of one planning issue carries.

    :param issue_key: The planning issue that caused the children.
    :returns: The label.
    """
    return f"{PLAN_LABEL_PREFIX}{issue_key}"


def source_of(label: str) -> str:
    """Read the planning issue key out of one label.

    :param label: A Jira label.
    :returns: The issue key, or an empty string when the label binds nothing.
    """
    if not label.startswith(PLAN_LABEL_PREFIX):
        return ""
    return label[len(PLAN_LABEL_PREFIX) :].strip()


class PlanningDraft(BaseModel):
    """One child issue a planning run wants, composed and not yet filed.

    The model is frozen for the reason :class:`~sodbreak.jira.groom.TicketDraft` is. The
    draft is read twice, once by the log line that says what the run will file and once by
    the create call, and the two readings have to agree.

    It carries the same three methods :class:`~sodbreak.jira.groom.TicketDraft` carries, so
    :meth:`~sodbreak.jira.client.JiraClient.create_issue` takes either one. It is a separate
    class rather than a reuse, because that one requires a target id. A planning child
    advances no target. It answers a question a person asked on the source issue.
    """

    model_config = ConfigDict(frozen=True)

    source_key: str = Field(min_length=1, description="The planning issue that caused this one.")
    project_key: str = Field(default="", description="The Jira project, from jira.project_key.")
    parent: str = Field(default="", description="The epic, from jira.epic.")
    issue_type: str = Field(default="", description="The type, from jira.framework_type.")
    summary: str = Field(default="")
    description: str = Field(default="")
    labels: tuple[str, ...] = Field(default=())

    def missing(self) -> str:
        """Name what stops this draft from being filed.

        The three settings are the same three a framework issue needs, and the message says
        the same thing, because the repair is the same. A planning child is ordinary cycle
        work under the same epic, so it takes ``jira.framework_type`` rather than a type
        setting of its own.

        :returns: One sentence naming every absent setting, or an empty string.
        """
        absent = [
            name
            for name, value in (
                ("jira.project_key", self.project_key),
                ("jira.epic", self.parent),
                ("jira.framework_type", self.issue_type),
            )
            if not value
        ]
        if not absent:
            return ""
        joined = ", ".join(absent)
        return (
            f"{joined} is empty. Each one is private, so the tracked configuration file "
            "leaves it blank. Set it in config/sodbreak.local.toml, or export the matching "
            "SODBREAK_ variable."
        )

    def fields(self) -> dict[str, Any]:
        """Render the draft as the ``fields`` object the create route takes.

        :returns: The mapping :meth:`~sodbreak.jira.client.JiraClient.create_issue` sends.
        """
        return {
            "project": {"key": self.project_key},
            "summary": self.summary,
            "description": self.description,
            "issuetype": {"name": self.issue_type},
            "labels": list(self.labels),
            "parent": {"key": self.parent},
        }


class LinkDraft(BaseModel):
    """One issue link, composed and not yet filed.

    Frozen, for the reason :class:`PlanningDraft` is.

    :ivar link_type: The Jira link type name, from ``jira.causes_link_type``.
    :ivar outward_key: The issue the outward description applies to. For a ``causes`` type
        this is the issue that causes the other one.
    :ivar inward_key: The issue the inward description applies to. For a ``causes`` type
        this is the issue that is caused.
    """

    model_config = ConfigDict(frozen=True)

    link_type: str = Field(min_length=1)
    outward_key: str = Field(min_length=1)
    inward_key: str = Field(min_length=1)

    def payload(self) -> dict[str, Any]:
        """Render the link as the object ``POST /issueLink`` takes.

        :returns: The mapping :meth:`~sodbreak.jira.client.JiraClient.link_issues` sends.
        """
        return {
            "type": {"name": self.link_type},
            "outwardIssue": {"key": self.outward_key},
            "inwardIssue": {"key": self.inward_key},
        }


def causes_link(cause_key: str, caused_key: str, link_type: str) -> LinkDraft:
    """Compose the link that says one issue caused another.

    The argument names say the relationship, and :class:`LinkDraft` says which Jira field
    each one lands in. See the module docstring for why that mapping is worth naming twice.

    :param cause_key: The issue that caused the other one. A planning run passes its own
        issue here.
    :param caused_key: The issue that was caused. A planning run passes the child.
    :param link_type: The Jira link type name, from ``jira.causes_link_type``.
    :returns: The link draft.
    """
    return LinkDraft(link_type=link_type, outward_key=cause_key, inward_key=caused_key)


def child_draft(
    source_key: str,
    summary: str,
    description: str,
    *,
    project_key: str = "",
    parent: str = "",
    issue_type: str = "",
) -> PlanningDraft:
    """Compose one child issue a planning run asked for.

    The child carries :func:`plan_label` and no kind label. So it enters the same queue as
    any other issue and runs as a :attr:`~sodbreak.models.work.WorkKind.CYCLE`, which is the
    whole point of filing it.

    :param source_key: The planning issue that caused this one.
    :param summary: The issue summary the run wrote.
    :param description: The issue description the run wrote.
    :param project_key: The Jira project, from ``jira.project_key``.
    :param parent: The epic, from ``jira.epic``.
    :param issue_type: The type, from ``jira.framework_type``.
    :returns: The draft.
    """
    return PlanningDraft(
        source_key=source_key,
        project_key=project_key,
        parent=parent,
        issue_type=issue_type,
        summary=summary.strip(),
        description=description.strip(),
        labels=(plan_label(source_key),),
    )
