"""The key design for the single DynamoDB table.

One table holds every record. The partition key groups the records a reader wants together,
and the sort key orders them inside the group. So one query returns a whole cycle, or every
ballot of one council, with no join and no second call.

====================== ============================== ===================================
Partition key          Sort key                       Holds
====================== ============================== ===================================
``PROJECT#<id>``       ``META``                       The project and its maturity
``PROJECT#<id>``       ``TARGET#<target_id>``         One target's state and last score
``PROJECT#<id>``       ``TICKET#<target_id>``         One framework issue, drafted or filed
``CYCLE#<cycle_id>``   ``META``                       The cycle record
``CYCLE#<cycle_id>``   ``STAGE#<n>#<stage>``          One stage record
``CYCLE#<cycle_id>``   ``VERDICT#<target_id>``        One verdict
``CYCLE#<cycle_id>``   ``PLAN``                       The plan the meta council wrote
``CYCLE#<cycle_id>``   ``CONVERSATION#<id>``          One re-openable Act conversation
``CYCLE#<cycle_id>``   ``CONTINUATION#<id>``          One Act turn a person asked for
``COUNCIL#<id>``       ``META``                       One council run
``COUNCIL#<id>``       ``BALLOT#<round>#<member>``    One ballot
``WORK#<issue_key>``   ``META``                       The Jira issue, its lease and branch
``WORK#<issue_key>``   ``QUESTION#<id>``              One question for a human
``WORK#<issue_key>``   ``SUMMARY#<iso_week>``         One week of delivered work
``WORKER``             ``WORKER#<worker_id>``         One worker's own heartbeat
====================== ============================== ===================================

The worker partition carries no id of its own. Every worker writes into one partition, so a
page reads every worker with one query. A worker is the one record kind a reader wants as a
whole set rather than one at a time.

One global secondary index, named by ``storage.status_index``, keys on ``status`` and
``updated_at``. The index is sparse on purpose. A record with no status never reaches it, so
the queue views and the dashboard read only what they need.

Two notes on the sort keys. A stage key carries its index before its name, so a prefix query
returns the stages in run order. A ballot key carries the round before the member, so a
prefix query returns one round.

:var SEPARATOR: The character that joins a key prefix to its value.
"""

from __future__ import annotations

__all__ = [
    "META",
    "SEPARATOR",
    "WORKER_PARTITION",
    "ballot_key",
    "ballot_round_prefix",
    "continuation_key",
    "continuation_prefix",
    "conversation_blob_key",
    "conversation_key",
    "conversation_prefix",
    "council_key",
    "cycle_key",
    "diff_blob_key",
    "evidence_blob_key",
    "plan_blob_key",
    "plan_key",
    "project_key",
    "question_key",
    "question_prefix",
    "scorecard_blob_key",
    "stage_key",
    "stage_prefix",
    "summary_key",
    "summary_prefix",
    "target_state_key",
    "ticket_key",
    "ticket_prefix",
    "transcript_blob_key",
    "verdict_key",
    "verdict_prefix",
    "work_key",
    "worker_key",
    "worker_prefix",
]

#: The character that joins a key prefix to its value.
SEPARATOR = "#"

#: The sort key of the one record that describes its whole partition.
META = "META"

#: The one partition every worker heartbeat shares. A reader needs this by itself, because
#: it reads every worker rather than one.
WORKER_PARTITION = "WORKER"


def project_key(project_id: str) -> tuple[str, str]:
    """Return the key of the project record.

    :param project_id: The project id.
    :returns: The partition key and the sort key.
    """
    return f"PROJECT{SEPARATOR}{project_id}", META


def target_state_key(project_id: str, target_id: str) -> tuple[str, str]:
    """Return the key of one target's state.

    The state sits in the project partition rather than the cycle partition, because the
    dashboard asks "how does this project stand" far more often than it asks about one
    cycle.

    :param project_id: The project id.
    :param target_id: The target id.
    :returns: The partition key and the sort key.
    """
    return f"PROJECT{SEPARATOR}{project_id}", f"TARGET{SEPARATOR}{target_id}"


def ticket_key(project_id: str, target_id: str) -> tuple[str, str]:
    """Return the key of one framework ticket.

    A ticket sits in the project partition beside the target state it belongs to. So one
    query returns the project, every target's state, and every ticket sodbreak drafted or
    filed, with no second call.

    :param project_id: The project id.
    :param target_id: The target the ticket advances.
    :returns: The partition key and the sort key.
    """
    return f"PROJECT{SEPARATOR}{project_id}", f"TICKET{SEPARATOR}{target_id}"


def ticket_prefix() -> str:
    """Return the sort key prefix that selects framework tickets.

    :returns: The prefix a query passes as ``sk_prefix``.
    """
    return f"TICKET{SEPARATOR}"


def cycle_key(cycle_id: str) -> tuple[str, str]:
    """Return the key of the cycle record.

    :param cycle_id: The cycle id.
    :returns: The partition key and the sort key.
    """
    return f"CYCLE{SEPARATOR}{cycle_id}", META


def stage_key(cycle_id: str, index: int, stage: str) -> tuple[str, str]:
    """Return the key of one stage record.

    The index comes before the stage name and carries a leading zero, so a prefix query
    returns the stages in run order rather than in alphabetical order.

    :param cycle_id: The cycle id.
    :param index: The position in the cycle, counting from zero.
    :param stage: The stage name, such as ``improve``.
    :returns: The partition key and the sort key.
    """
    return f"CYCLE{SEPARATOR}{cycle_id}", f"STAGE{SEPARATOR}{index:02d}{SEPARATOR}{stage}"


def stage_prefix() -> str:
    """Return the sort key prefix that selects stage records.

    One query with this prefix returns every stage of one cycle, in run order. A resumed
    cycle reads them back, because the stage records are the only durable account of what
    already ran.

    :returns: The prefix a query passes as ``sk_prefix``.
    """
    return f"STAGE{SEPARATOR}"


def verdict_key(cycle_id: str, target_id: str) -> tuple[str, str]:
    """Return the key of one verdict.

    :param cycle_id: The cycle id.
    :param target_id: The target id.
    :returns: The partition key and the sort key.
    """
    return f"CYCLE{SEPARATOR}{cycle_id}", f"VERDICT{SEPARATOR}{target_id}"


def verdict_prefix() -> str:
    """Return the sort key prefix that selects verdicts.

    One query with this prefix returns every verdict of one cycle. A resumed cycle reads
    them back, because the Plan stage needs the Improve verdicts and nothing else holds
    them.

    :returns: The prefix a query passes as ``sk_prefix``.
    """
    return f"VERDICT{SEPARATOR}"


def plan_key(cycle_id: str) -> tuple[str, str]:
    """Return the key of the plan the meta council wrote.

    :param cycle_id: The cycle id.
    :returns: The partition key and the sort key.
    """
    return f"CYCLE{SEPARATOR}{cycle_id}", "PLAN"


def conversation_key(cycle_id: str, conversation_id: str) -> tuple[str, str]:
    """Return the key of one re-openable Act conversation.

    The conversation sits in the cycle partition, so one query returns a cycle and every
    conversation it holds.

    :param cycle_id: The cycle id.
    :param conversation_id: The conversation id.
    :returns: The partition key and the sort key.
    """
    return f"CYCLE{SEPARATOR}{cycle_id}", f"CONVERSATION{SEPARATOR}{conversation_id}"


def conversation_prefix() -> str:
    """Return the sort key prefix that selects conversations.

    One query with this prefix returns every conversation of one cycle, and it leaves the
    ``META`` record out.

    :returns: The prefix a query passes as ``sk_prefix``.
    """
    return f"CONVERSATION{SEPARATOR}"


def continuation_key(cycle_id: str, continuation_id: str) -> tuple[str, str]:
    """Return the key of one requested Act turn.

    The turn sits in the cycle partition, so one query returns a cycle and every turn a
    person has asked it for. ``CONTINUATION`` and ``CONVERSATION`` share three letters and
    no more, so neither prefix query reads the other kind.

    :param cycle_id: The cycle id.
    :param continuation_id: The continuation id.
    :returns: The partition key and the sort key.
    """
    return f"CYCLE{SEPARATOR}{cycle_id}", f"CONTINUATION{SEPARATOR}{continuation_id}"


def continuation_prefix() -> str:
    """Return the sort key prefix that selects requested turns.

    :returns: The prefix a query passes as ``sk_prefix``.
    """
    return f"CONTINUATION{SEPARATOR}"


def council_key(council_id: str) -> tuple[str, str]:
    """Return the key of one council run.

    :param council_id: The council id.
    :returns: The partition key and the sort key.
    """
    return f"COUNCIL{SEPARATOR}{council_id}", META


def ballot_key(council_id: str, round_number: int, member_id: str) -> tuple[str, str]:
    """Return the key of one ballot.

    :param council_id: The council id.
    :param round_number: The round, counting from one.
    :param member_id: The member id.
    :returns: The partition key and the sort key.
    """
    return (
        f"COUNCIL{SEPARATOR}{council_id}",
        f"BALLOT{SEPARATOR}{round_number:02d}{SEPARATOR}{member_id}",
    )


def ballot_round_prefix(round_number: int | None = None) -> str:
    """Return the sort key prefix that selects ballots.

    :param round_number: One round, or None for every round.
    :returns: The prefix a query passes as ``sk_prefix``.
    """
    if round_number is None:
        return f"BALLOT{SEPARATOR}"
    return f"BALLOT{SEPARATOR}{round_number:02d}{SEPARATOR}"


def work_key(issue_key: str) -> tuple[str, str]:
    """Return the key of one work item.

    :param issue_key: The Jira issue key, such as ``SOD-412``.
    :returns: The partition key and the sort key.
    """
    return f"WORK{SEPARATOR}{issue_key}", META


def question_key(issue_key: str, question_id: str) -> tuple[str, str]:
    """Return the key of one question.

    A question sits in the work partition, so one query returns an issue and every
    question it raised.

    :param issue_key: The Jira issue key.
    :param question_id: The question id.
    :returns: The partition key and the sort key.
    """
    return f"WORK{SEPARATOR}{issue_key}", f"QUESTION{SEPARATOR}{question_id}"


def question_prefix() -> str:
    """Return the sort key prefix that selects questions.

    One query with this prefix returns every question on one issue, and it leaves the
    ``META`` record out.

    :returns: The prefix a query passes as ``sk_prefix``.
    """
    return f"QUESTION{SEPARATOR}"


def summary_key(issue_key: str, week: str) -> tuple[str, str]:
    """Return the key of one week of delivered work.

    A summary sits in the work partition, so one query returns an issue, its questions,
    and every weekly summary together. The week sorts as it reads, because an ISO week
    carries the year first and a zero padded number second.

    :param issue_key: The Jira issue key.
    :param week: The ISO week, such as ``2026-W52``.
    :returns: The partition key and the sort key.
    """
    return f"WORK{SEPARATOR}{issue_key}", f"SUMMARY{SEPARATOR}{week}"


def summary_prefix() -> str:
    """Return the sort key prefix that selects weekly summaries.

    One query with this prefix returns every week of work on one issue, oldest first.

    :returns: The prefix a query passes as ``sk_prefix``.
    """
    return f"SUMMARY{SEPARATOR}"


def worker_key(worker_id: str) -> tuple[str, str]:
    """Return the key of one worker's heartbeat.

    Every worker writes into one partition. So the header reads every worker with one
    query, which is what a page showing whether anything runs needs.

    :param worker_id: The worker id, which matches a lease owner.
    :returns: The partition key and the sort key.
    """
    return WORKER_PARTITION, f"{WORKER_PARTITION}{SEPARATOR}{worker_id}"


def worker_prefix() -> str:
    """Return the sort key prefix that selects worker heartbeats.

    One query with this prefix returns every worker that has ever written. A worker that
    never comes back leaves its last record behind, which is what tells a reader it died
    rather than never existed.

    :returns: The prefix a query passes as ``sk_prefix``.
    """
    return f"{WORKER_PARTITION}{SEPARATOR}"


def transcript_blob_key(cycle_id: str, council_id: str) -> str:
    """Return the blob key of one council transcript.

    :param cycle_id: The cycle id. Use ``standalone`` for a council run outside a cycle.
    :param council_id: The council id.
    :returns: The object key.
    """
    return f"transcripts/{cycle_id}/{council_id}.jsonl"


def evidence_blob_key(cycle_id: str, target_id: str) -> str:
    """Return the blob key of one evidence pack.

    The pack is stored, not only hashed. A verdict that looks wrong is far easier to
    explain when you can read exactly what the council saw.

    :param cycle_id: The cycle id.
    :param target_id: The target id.
    :returns: The object key.
    """
    return f"evidence/{cycle_id}/{target_id}.json"


def scorecard_blob_key(cycle_id: str, stage: str) -> str:
    """Return the blob key of one scorecard.

    One cycle writes two scorecards. Improve writes the first and Observe writes the
    second, so the stage name is part of the key.

    :param cycle_id: The cycle id.
    :param stage: The stage that wrote it, normally ``improve`` or ``observe``.
    :returns: The object key.
    """
    return f"scorecards/{cycle_id}/{stage}.json"


def plan_blob_key(cycle_id: str) -> str:
    """Return the blob key of one plan.

    The record store holds the plan too. This copy is the readable one, and the web UI
    streams it rather than reading a record.

    :param cycle_id: The cycle id.
    :returns: The object key.
    """
    return f"plans/{cycle_id}/plan.json"


def conversation_blob_key(cycle_id: str) -> str:
    """Return the blob key of one cycle's conversation entries.

    One file holds every conversation in the cycle, because
    :class:`~sodbreak.act.conversations.BlobConversationStore` reads an entry by its id with
    no conversation id in hand. That module's docstring carries the whole argument.

    :param cycle_id: The cycle id.
    :returns: The object key.
    """
    return f"conversations/{cycle_id}/entries.jsonl"


def diff_blob_key(cycle_id: str, step_id: str) -> str:
    """Return the blob key of one Act stage diff.

    :param cycle_id: The cycle id.
    :param step_id: The plan step id.
    :returns: The object key.
    """
    return f"diffs/{cycle_id}/{step_id}.patch"
