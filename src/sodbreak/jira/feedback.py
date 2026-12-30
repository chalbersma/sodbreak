"""How the loop asks a person something, and how the answer comes back.

Two things raise a question. A stage may need an answer it cannot derive from the issue
text. The Act stage may hit an approval gate, because the harness raises
``ApprovalRequired`` for a command that matches its ask list. Both land in one queue, so a
person reads one list rather than two.

An answer arrives through either of two doors. The web UI writes it straight onto the
question record. A person who prefers Jira writes a comment instead, and
:meth:`FeedbackChannel.poll` reads it. One queue, two doors, one record.

Matching a comment to a question needs a marker, and the marker has to survive a person
quoting the comment or replying under it. So the posted comment carries
``[sodbreak:<question id>]`` and it states the exact reply format. The poller then matches
on the question id rather than on the comment order, which a reordered thread would break.

One rule holds the unattended path open. A question may carry an expiry. Past that moment
:meth:`FeedbackChannel.expire` turns it into a denial, so a worker never blocks forever on
a question nobody read. That mirrors the harness ``DenyUnanswered`` behavior, and it is the
reason a long run can finish while a person sleeps.
"""

from __future__ import annotations

import datetime as dt
import re
import uuid
from dataclasses import dataclass
from typing import TYPE_CHECKING

from sodbreak.models.work import Question, QuestionKind, QuestionStatus
from sodbreak.storage.base import Record, RecordKind
from sodbreak.storage.keys import question_key, question_prefix, work_key

if TYPE_CHECKING:  # pragma: no cover - import only for the type checker
    from sodbreak.config import Settings
    from sodbreak.jira.client import JiraClient
    from sodbreak.storage.base import RecordStore

__all__ = [
    "DENIAL",
    "FeedbackChannel",
    "answer_pattern",
    "marker_for",
    "new_question_id",
]

#: The answer an expired question gets. The Act stage reads this as a refusal.
DENIAL = "denied: nobody answered in time"


def new_question_id() -> str:
    """Build an id for one question.

    :returns: A short hexadecimal id.
    """
    return uuid.uuid4().hex[:12]


def marker_for(question_id: str) -> str:
    """Return the marker a Jira comment carries.

    :param question_id: The question id.
    :returns: The marker text.
    """
    return f"[sodbreak:{question_id}]"


def answer_pattern(question_id: str) -> re.Pattern[str]:
    """Build the pattern that finds an answer to one question.

    The pattern is anchored to the start of a line rather than to the start of the comment,
    because a person often writes a sentence first and the answer line second.

    :param question_id: The question id.
    :returns: The compiled pattern. Group 1 holds the answer text.
    """
    return re.compile(
        rf"^\s*sodbreak\s+answer\s+{re.escape(question_id)}\s*:\s*(.+)$",
        re.IGNORECASE | re.MULTILINE,
    )


def _now() -> dt.datetime:
    """Return the current time, with a zone attached.

    :returns: The current UTC time.
    """
    return dt.datetime.now(tz=dt.UTC)


@dataclass(slots=True)
class FeedbackChannel:
    """Ask a person a question, and collect the answer.

    The record store is the required part and the Jira client is not. The web UI answers a
    question by writing the record, and it holds no Jira credential. So
    :attr:`client` accepts ``None``, and the two methods that reach Jira,
    :meth:`ask` and :meth:`poll`, check it first. Every other method works on the record
    store alone.

    :ivar records: The record store that holds the question.
    :ivar client: The Jira client, or ``None`` for a process that cannot reach Jira.
    :ivar comment_on_question: Post a Jira comment as well as storing the record. A dry
        run turns this off, so a test never writes to a real board.
    :ivar project_id: The project every question this channel raises belongs to. The
        question key names the issue alone, so a page checks this before it shows one.
    """

    records: RecordStore
    client: JiraClient | None = None
    comment_on_question: bool = True
    project_id: str = ""

    @classmethod
    def from_settings(
        cls, settings: Settings, *, records: RecordStore, client: JiraClient | None = None
    ) -> FeedbackChannel:
        """Build the channel from the resolved settings.

        :param settings: The resolved settings.
        :param records: The record store.
        :param client: The Jira client. ``None`` builds a channel that never posts.
        :returns: The channel.
        """
        return cls(
            client=client,
            records=records,
            comment_on_question=settings.jira.comment_on_question,
            project_id=settings.project.id,
        )

    def _record(self, question: Question, *, version: int = 0) -> Record:
        """Build the record that holds one question.

        :param question: The question.
        :param version: The version to write.
        :returns: The record.
        """
        pk, sk = question_key(question.issue_key, question.id)
        return Record(
            pk=pk,
            sk=sk,
            kind=RecordKind.QUESTION,
            data=question.model_dump(mode="json"),
            status=question.status.value,
            version=version,
        )

    def comment_body(self, question: Question) -> str:
        """Render the Jira comment that carries one question.

        The comment states the reply format in full, because a person who has to guess it
        answers in prose and the poller then finds nothing.

        :param question: The question.
        :returns: The comment text.
        """
        lines = [f"{marker_for(question.id)} sodbreak needs an answer.", "", question.text]
        if question.context:
            lines += ["", f"Context: {question.context}"]
        if question.options:
            lines += ["", f"Allowed answers: {', '.join(question.options)}"]
        lines += [
            "",
            f"Reply with a comment that holds this line: sodbreak answer {question.id}: "
            "your answer",
        ]
        if question.expires_at is not None:
            lines += ["", f"No answer by {question.expires_at.isoformat()} counts as a refusal."]
        return "\n".join(lines)

    def ask(
        self,
        issue_key: str,
        text: str,
        *,
        kind: QuestionKind = QuestionKind.CLARIFICATION,
        context: str = "",
        options: list[str] | None = None,
        cycle_id: str | None = None,
        step_id: str | None = None,
        tool_call_id: str | None = None,
        expires_in: int | None = None,
        question_id: str | None = None,
    ) -> Question:
        """Raise one question for a person.

        The record is written before the comment is posted. That order matters. A stored
        question with no comment is a question a person can still find in the web UI. A
        posted comment with no record is a question that answers into nothing.

        :param issue_key: The Jira issue key.
        :param text: What the loop needs to know.
        :param kind: Why the loop is asking.
        :param context: What the loop was doing.
        :param options: The allowed answers. Empty means free text.
        :param cycle_id: The cycle that raised the question.
        :param step_id: The plan step that raised the question.
        :param tool_call_id: The harness tool call an approval answers. The resumed run
            matches the answer to its request by this id, so an approval that drops it
            cannot resume and the agent asks again.
        :param expires_in: Seconds until an unanswered question becomes a denial. ``None``
            makes it wait.
        :param question_id: An explicit id. ``None`` generates one.
        :returns: The stored question.
        """
        now = _now()
        question = Question(
            id=question_id or new_question_id(),
            issue_key=issue_key,
            project_id=self.project_id,
            kind=kind,
            text=text,
            context=context,
            options=list(options or []),
            cycle_id=cycle_id,
            step_id=step_id,
            tool_call_id=tool_call_id,
            created_at=now,
            expires_at=None if expires_in is None else now + dt.timedelta(seconds=expires_in),
        )
        self.records.put(self._record(question))
        if self.comment_on_question and self.client is not None:
            comment_id = self.client.add_comment(issue_key, self.comment_body(question))
            if comment_id:
                question = question.model_copy(update={"jira_comment_id": comment_id})
                self.records.put(self._record(question))
        return question

    def get(self, issue_key: str, question_id: str) -> Question | None:
        """Read one question.

        :param issue_key: The Jira issue key.
        :param question_id: The question id.
        :returns: The question, or None when it is absent.
        """
        pk, sk = question_key(issue_key, question_id)
        record = self.records.get(pk, sk)
        if record is None:
            return None
        return Question.model_validate(record.data)

    def questions(self, issue_key: str) -> list[Question]:
        """Read every question raised on one issue.

        :param issue_key: The Jira issue key.
        :returns: The questions, in id order.
        """
        pk, _ = work_key(issue_key)
        return [
            Question.model_validate(record.data)
            for record in self.records.query(pk, sk_prefix=question_prefix())
        ]

    def open_questions(self, issue_key: str) -> list[Question]:
        """Read the questions on one issue that still wait on a person.

        :param issue_key: The Jira issue key.
        :returns: The open questions.
        """
        return [
            question
            for question in self.questions(issue_key)
            if question.status is QuestionStatus.OPEN
        ]

    def _write_answer(
        self, question: Question, text: str, *, by: str, status: QuestionStatus
    ) -> Question:
        """Store one answer against one question.

        :param question: The question to answer.
        :param text: The answer.
        :param by: Who answered.
        :param status: The status to record.
        :returns: The answered question.
        """
        answered = question.model_copy(
            update={
                "answer": text,
                "answered_by": by,
                "answered_at": _now(),
                "status": status,
            }
        )
        self.records.put(self._record(answered))
        return answered

    def answer(
        self, issue_key: str, question_id: str, text: str, *, by: str = "web"
    ) -> Question | None:
        """Record an answer that arrived through the web UI.

        An answer to a question that is not open is refused rather than applied. A second
        answer would otherwise overwrite the first one silently, and the first one may
        already have changed what the loop did.

        :param issue_key: The Jira issue key.
        :param question_id: The question id.
        :param text: The answer.
        :param by: Who answered.
        :returns: The answered question, or None when the question is absent or closed.
        """
        question = self.get(issue_key, question_id)
        if question is None or question.status is not QuestionStatus.OPEN:
            return None
        if question.options and text not in question.options:
            return None
        return self._write_answer(question, text, by=by, status=QuestionStatus.ANSWERED)

    def poll(self, issue_key: str) -> list[Question]:
        """Read the Jira comments and apply any answer they hold.

        One Jira call covers every open question on the issue, because the comments arrive
        together. So a worker with five open questions still polls once.

        :param issue_key: The Jira issue key.
        :returns: The questions this call answered. An empty list means nothing changed.
        """
        waiting = self.open_questions(issue_key)
        if not waiting or self.client is None:
            return []
        comments = self.client.comments(issue_key)
        bodies = [
            (self.client.comment_text(comment), self.client.comment_author(comment))
            for comment in comments
        ]
        answered: list[Question] = []
        for question in waiting:
            pattern = answer_pattern(question.id)
            for body, author in bodies:
                found = pattern.search(body)
                if found is None:
                    continue
                text = found.group(1).strip()
                if question.options and text not in question.options:
                    continue
                answered.append(
                    self._write_answer(
                        question,
                        text,
                        by=author or "jira",
                        status=QuestionStatus.ANSWERED,
                    )
                )
                break
        return answered

    def expire(self, issue_key: str) -> list[Question]:
        """Turn every lapsed question into a denial.

        This is what keeps an unattended worker moving. A question past its expiry becomes
        a refusal rather than an open wait, so the Act stage gets an answer it can act on.

        :param issue_key: The Jira issue key.
        :returns: The questions this call expired.
        """
        now = _now()
        expired: list[Question] = []
        for question in self.open_questions(issue_key):
            if question.expires_at is None or now < question.expires_at:
                continue
            lapsed = question.model_copy(
                update={
                    "status": QuestionStatus.EXPIRED,
                    "answer": DENIAL,
                    "answered_by": "sodbreak",
                    "answered_at": now,
                }
            )
            self.records.put(self._record(lapsed))
            expired.append(lapsed)
        return expired

    def withdraw(self, issue_key: str, question_id: str) -> Question | None:
        """Close one question that no longer needs an answer.

        A cycle that fails for another reason leaves its questions behind. Withdrawing
        them keeps the human queue honest.

        :param issue_key: The Jira issue key.
        :param question_id: The question id.
        :returns: The withdrawn question, or None when it is absent or already closed.
        """
        question = self.get(issue_key, question_id)
        if question is None or question.status is not QuestionStatus.OPEN:
            return None
        withdrawn = question.model_copy(update={"status": QuestionStatus.WITHDRAWN})
        self.records.put(self._record(withdrawn))
        return withdrawn
