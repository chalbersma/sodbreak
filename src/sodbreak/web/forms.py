"""The forms a person submits.

A form carries a CSRF token, which :class:`flask_wtf.CSRFProtect` checks on every post.
That is the reason an answer and a maturity decision arrive through a form rather than
through the API. An API client cannot carry the token, and an answer releases a blocked
cycle, so the write deserves a confirm step.

A requeue has a form too, and it also has an API route. The API route needs an explicit
CSRF exemption, which :func:`~sodbreak.web.api.register_api` grants. The write is small and
it is reversible, so the exemption is defensible where one for the maturity decision would
not be. ``possible_todo.md`` records the authentication work that exemption still needs.

:var MAX_ANSWER: How long a free text answer may be.
"""

from __future__ import annotations

from flask_wtf import FlaskForm
from wtforms import BooleanField, SelectField, StringField, SubmitField, TextAreaField
from wtforms.fields.choices import SelectChoice
from wtforms.validators import DataRequired, Length

from sodbreak.loop.continuations import MAX_MESSAGE
from sodbreak.web.writer import TOKEN_MULTIPLIERS

__all__ = [
    "MAX_ANSWER",
    "AnswerForm",
    "ProposalForm",
    "RequestTicketForm",
    "RequeueForm",
    "SayForm",
    "StartNowForm",
]

#: How long a free text answer may be.
MAX_ANSWER = 2000


class AnswerForm(FlaskForm):
    """Answer one open question.

    One field covers both question shapes. A question with options renders a select, and a
    question with none renders a text box. Both post the same field name, and
    :meth:`~sodbreak.jira.feedback.FeedbackChannel.answer` refuses an answer that is not
    one of the offered options. So the option check stays in one place rather than in the
    form and the channel both.
    """

    answer = StringField(
        "Answer",
        validators=[DataRequired(), Length(max=MAX_ANSWER)],
        description="What the loop should do. An option question accepts only its options.",
    )
    submit = SubmitField("Answer")


class ProposalForm(FlaskForm):
    """Confirm or refuse the open maturity proposal.

    Two submit fields rather than one hidden decision field. The pressed button names the
    decision, so a replayed post cannot turn a refusal into a promotion.
    """

    confirm = SubmitField("Confirm the change")
    reject = SubmitField("Leave the maturity alone")


class SayForm(FlaskForm):
    """Tell one cycle to run one more Act turn.

    The route reads the cycle id from the path, so the form names no cycle.

    A text area rather than a text box. The message is an instruction to an agent, and a
    person writes more than one line of it. The length bound matches
    :data:`~sodbreak.loop.continuations.MAX_MESSAGE`, so the form and the writer refuse the
    same thing rather than two different things.
    """

    message = TextAreaField(
        "Tell the agent what to do",
        validators=[DataRequired(), Length(max=MAX_MESSAGE)],
        description="One instruction. The agent keeps what it already knows about the work.",
    )
    say = SubmitField("Run another turn")


class RequeueForm(FlaskForm):
    """Return one failed work item to the queue.

    The route reads the issue key from the path, so the form names no issue. A replayed post
    is harmless, because :meth:`~sodbreak.web.writer.StoreWriter.requeue` refuses an item
    that is not failed.

    Three fields a person edits.

    The token multiplier
        A run that reached the cycle token ceiling stops mid plan, so a retry under the
        same ceiling reaches the same place. The stage table marks that case, which is how
        a person knows to raise it.

        The choices come from :data:`~sodbreak.web.writer.TOKEN_MULTIPLIERS`, and
        ``coerce`` makes the submitted value a float. A value outside the list fails
        validation, so the writer's own range check covers the API route alone.

    The origin refresh
        A person who fixed the branch by hand and pushed needs the next cycle to start
        from that commit. This box asks for it. It defaults to false, because it discards
        whatever the failed run left uncommitted in the worktree.

    The commit discard
        A cycle can leave a branch worse than it found it, and every later cycle then
        builds on what it left. This box throws the branch away and starts the next cycle
        from the default branch. It defaults to false, and its label warns, because it
        discards every commit the branch holds.

    :meth:`validate` refuses the two boxes together. They ask for opposite moves, so a
    person who ticked both has not decided which they want. The writer refuses the pair
    too, which covers the API route.

    ``SelectChoice`` rather than a plain tuple. wtforms 3.3 deprecated the tuple form, and
    it removes it in 3.4.
    """

    token_multiplier = SelectField(
        "Token ceiling",
        choices=[SelectChoice(value=str(value), label=label) for value, label in TOKEN_MULTIPLIERS],
        coerce=float,
        default=1.0,
        description="Raise the cycle token ceiling for this attempt alone.",
    )
    refresh_from_origin = BooleanField(
        "Grab fresh commits from origin",
        default=False,
        description="Reset the work branch onto the commit origin holds. This discards "
        "uncommitted work in the worktree.",
    )
    discard_commits = BooleanField(
        "Discard every commit on this branch",
        default=False,
        description="Reset the work branch onto the default branch. The push then forces, "
        "and the open pull request shows the new work alone.",
    )
    requeue = SubmitField("Try this issue again")

    def validate(self, extra_validators: dict[str, list[object]] | None = None) -> bool:
        """Check the fields, then refuse the two reset boxes together.

        :param extra_validators: Validators the caller added, which wtforms passes through.
        :returns: True when the form is valid.
        """
        if not super().validate(extra_validators):
            return False
        if self.refresh_from_origin.data and self.discard_commits.data:
            message = (
                "Pick one. The refresh takes what origin holds for this branch, and the "
                "discard throws the branch away and starts from the default branch."
            )
            self.refresh_from_origin.errors = [*self.refresh_from_origin.errors, message]
            self.discard_commits.errors = [*self.discard_commits.errors, message]
            return False
        return True


class StartNowForm(FlaskForm):
    """Start one held work item before its delay elapses.

    The route reads the issue key from the path, so the form names no issue. One submit
    field and nothing to edit, because the decision carries no options.

    A replayed post is harmless, because the flag already reads true and
    :meth:`~sodbreak.web.writer.StoreWriter.start_now` refuses an item that is not queued.
    """

    start = SubmitField("Start this issue now")


class RequestTicketForm(FlaskForm):
    """Ask the worker to file the Jira issue one failing target deserves.

    The route reads the target id from the path, so the form names no target. One submit
    field and nothing to edit, because sodbreak composes the whole issue from the verdict.

    A replayed post is nearly harmless. The record already reads requested, and
    :meth:`~sodbreak.web.writer.StoreWriter.request_ticket` refuses a target whose issue is
    already open. A post that lands twice before the worker polls files one issue, because
    the groom reads the record once per pass.
    """

    request = SubmitField("File this issue")
