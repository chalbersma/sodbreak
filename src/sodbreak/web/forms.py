"""The two forms a person submits.

A form carries a CSRF token, which :class:`flask_wtf.CSRFProtect` checks on every post.
That is the reason both human writes arrive through a form rather than through the API. An
API client cannot carry the token, and an answer releases a blocked cycle, so the write
deserves a confirm step.

:var MAX_ANSWER: How long a free text answer may be.
"""

from __future__ import annotations

from flask_wtf import FlaskForm
from wtforms import StringField, SubmitField
from wtforms.validators import DataRequired, Length

__all__ = ["MAX_ANSWER", "AnswerForm", "ProposalForm"]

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
