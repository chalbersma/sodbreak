"""The platform dashboard: one card per project the person may read.

This is the page the brand link and the root URL reach. It lists the projects, each with its
maturity, its queue switch, its open questions, and its last cycle. An admin also sees the
disabled projects and the link that creates a new one.

Every card reads its project through :func:`~sodbreak.web.scope.scope_for`, so the numbers
come from the same reader the project's own dashboard uses. A project whose store read fails
renders with its numbers blank rather than taking the page down, because a platform page is
where a person goes to see which project is unwell.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING

from flask import Blueprint, render_template

from sodbreak.logging import get_logger
from sodbreak.storage.base import StorageError
from sodbreak.web.scope import scope_for
from sodbreak.web.security import current_principal, requires_login
from sodbreak.web.views import visible_projects

if TYPE_CHECKING:  # pragma: no cover - import only for the type checker
    from sodbreak.models.cycle import Cycle
    from sodbreak.models.project import ProjectConfig
    from sodbreak.models.score import ProjectState

__all__ = ["ProjectCard", "bp"]

LOGGER = get_logger(__name__)

bp = Blueprint("projects", __name__)


@dataclass(slots=True)
class ProjectCard:
    """What one card on the platform dashboard shows.

    :ivar project: The project record.
    :ivar state: Its maturity and queue switch, or ``None`` when the store did not answer.
    :ivar open_questions: How many questions wait on a person.
    :ivar last_cycle: The newest cycle, or ``None``.
    :ivar role: The role the person holds there, as a word, or ``admin``.
    :ivar error: Why the numbers are blank, when they are.
    :ivar spend_30d: Dollars spent over the last thirty days. The template shows it to a
        platform admin alone, because spend is the platform's business.
    """

    project: ProjectConfig
    state: ProjectState | None = None
    open_questions: int = 0
    last_cycle: Cycle | None = None
    role: str = ""
    error: str = ""
    spend_30d: float = 0.0


@bp.route("/")
@requires_login
def index() -> str:
    """Render the platform dashboard.

    :returns: The page.
    """
    principal = current_principal()
    assert principal is not None  # The rule admits a signed in user alone.
    cards = [_card(project, principal.role_in(project.id)) for project in visible_projects()]
    return render_template("projects/index.html", cards=cards, is_admin=principal.is_admin)


def _card(project: ProjectConfig, role: object) -> ProjectCard:
    """Build one card, reading the project through its own scope.

    :param project: The project.
    :param role: The role the person holds there.
    :returns: The card.
    """
    card = ProjectCard(project=project, role=str(role) if role is not None else "")
    try:
        held = scope_for(project)
        card.state = held.reader.project()
        card.open_questions = len(held.reader.open_questions())
        cycles = held.reader.cycles(limit=1)
        card.last_cycle = cycles[0] if cycles else None
        card.spend_30d = sum(day.usd for day in held.reader.spend(30))
    except StorageError as exc:
        LOGGER.warning("a project card could not be read", extra={"project": project.id})
        card.error = str(exc)
    return card
