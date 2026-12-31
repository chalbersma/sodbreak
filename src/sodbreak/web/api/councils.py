"""The council endpoints.

A council scores one target, and the council shape is the experiment this platform exists
to run. So every ballot and every discussion turn is readable here, not only the verdict.

The ballots come from the record store and the transcript comes from the blob store.
:meth:`~sodbreak.web.reader.StoreReader.transcript_key` builds the key from the run, so the
transcript needs no stored pointer.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from flask.views import MethodView
from flask_smorest import Blueprint, abort

from sodbreak.models.auth import Role
from sodbreak.web.api.schemas import BallotSchema, CouncilRunSchema, TranscriptEventSchema
from sodbreak.web.scope import scope
from sodbreak.web.security import requires

if TYPE_CHECKING:  # pragma: no cover - import only for the type checker
    from sodbreak.models.council import Ballot, CouncilRun, TranscriptEvent

__all__ = ["blp"]

blp = Blueprint(
    "councils",
    __name__,
    description="One council scores one target. Every ballot and every turn is logged.",
)


def _run(council_id: str) -> CouncilRun:
    """Read one council run, or stop with a 404.

    :param council_id: The council id.
    :returns: The run.
    """
    found = scope().reader.council(council_id)
    if found is None:
        abort(404, message=f"no council {council_id!r} is recorded")
    return found


@blp.route("/councils/<council_id>")
class CouncilDetail(MethodView):
    """What shape one council ran with, and what it cost."""

    decorators = (requires(Role.WATCHER),)

    @blp.response(200, CouncilRunSchema)
    def get(self, council_id: str) -> CouncilRun:
        """Read one council run.

        :param council_id: The council id.
        :returns: The run.
        """
        return _run(council_id)


@blp.route("/councils/<council_id>/ballots")
class CouncilBallots(MethodView):
    """Every ballot one council collected."""

    decorators = (requires(Role.WATCHER),)

    @blp.response(200, BallotSchema(many=True))
    def get(self, council_id: str) -> list[Ballot]:
        """Read the ballots of one council.

        Round one is the honest disagreement signal, because no member has seen another
        ballot yet. The later rounds show what the discussion moved.

        :param council_id: The council id.
        :returns: The ballots, in round then member order.
        """
        return scope().reader.ballots(council_id)


@blp.route("/councils/<council_id>/transcript")
class CouncilTranscript(MethodView):
    """The JSON Lines transcript of one council."""

    decorators = (requires(Role.WATCHER),)

    @blp.response(200, TranscriptEventSchema(many=True))
    def get(self, council_id: str) -> list[TranscriptEvent]:
        """Read the transcript of one council.

        The transcript grows while the council runs, so a poll returns the events so far
        rather than failing on a half written last line.

        :param council_id: The council id.
        :returns: The events, in the order the council wrote them.
        """
        return scope().reader.council_transcript(_run(council_id))


@blp.route("/councils/<council_id>/ballots/<int:round_number>")
class CouncilRoundBallots(MethodView):
    """The ballots of one round."""

    decorators = (requires(Role.WATCHER),)

    @blp.response(200, BallotSchema(many=True))
    def get(self, council_id: str, round_number: int) -> Any:
        """Read the ballots of one round.

        :param council_id: The council id.
        :param round_number: The round, counting from one.
        :returns: The ballots, in member order.
        """
        if round_number < 1:
            abort(422, message="a round number starts at 1")
        return scope().reader.ballots(council_id, round_number=round_number)
