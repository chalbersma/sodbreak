"""The platform queue: what runs or waits, across every project the person may read.

Four lists, each a sweep over the projects the person may read. The cycles that run or wait
on a person. The work that is queued, leased, or running. The questions that wait on a
person. The turns a person asked for that a worker has not finished.

Every row carries its project, and every link names it, so a person reading the whole fleet
can step into the one project that needs them.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import TYPE_CHECKING

from flask import Blueprint, render_template

from sodbreak.logging import get_logger
from sodbreak.models.cycle import CycleStatus
from sodbreak.models.work import WorkItemStatus
from sodbreak.storage.base import StorageError
from sodbreak.web.scope import scope_for
from sodbreak.web.security import requires_login
from sodbreak.web.views import visible_projects

if TYPE_CHECKING:  # pragma: no cover - import only for the type checker
    from sodbreak.models.cycle import Continuation, Cycle
    from sodbreak.models.project import ProjectConfig
    from sodbreak.models.work import Question, WorkItem

__all__ = ["PlatformQueue", "bp", "platform_queue"]

LOGGER = get_logger(__name__)

bp = Blueprint("queue", __name__, url_prefix="/queue")

#: The cycle statuses the queue lists: the ones that are not finished.
_LIVE_CYCLES = (CycleStatus.RUNNING, CycleStatus.BLOCKED, CycleStatus.PENDING)

#: The work statuses the queue lists: the ones a worker may still touch.
_LIVE_WORK = (WorkItemStatus.QUEUED, WorkItemStatus.LEASED, WorkItemStatus.RUNNING)


@dataclass(slots=True)
class PlatformQueue:
    """What the queue page and the queue endpoint both render.

    :ivar projects: The project ids the sweep covered.
    :ivar cycles: The cycles that run or wait, newest first.
    :ivar work: The work a worker may still touch, newest first.
    :ivar questions: The questions that wait on a person, newest first.
    :ivar asks: The turns a worker has not finished, oldest first.
    :ivar titles: A project id mapped to the name a page shows.
    :ivar errors: A project id mapped to why its rows are missing.
    """

    projects: list[str] = field(default_factory=list)
    cycles: list[Cycle] = field(default_factory=list)
    work: list[WorkItem] = field(default_factory=list)
    questions: list[Question] = field(default_factory=list)
    asks: list[Continuation] = field(default_factory=list)
    titles: dict[str, str] = field(default_factory=dict)
    errors: dict[str, str] = field(default_factory=dict)


def platform_queue(projects: list[ProjectConfig]) -> PlatformQueue:
    """Sweep the given projects and gather what runs or waits in each.

    :param projects: The projects to sweep.
    :returns: The gathered rows.
    """
    gathered = PlatformQueue()
    for project in projects:
        gathered.projects.append(project.id)
        gathered.titles[project.id] = project.title()
        try:
            held = scope_for(project)
            for status in _LIVE_CYCLES:
                gathered.cycles += held.reader.cycles(status=status)
            for status in _LIVE_WORK:
                gathered.work += held.reader.work_items(status=status)
            gathered.questions += held.reader.open_questions()
            gathered.asks += [
                ask for ask in held.writer.turns.waiting() if ask.project_id == project.id
            ]
        except StorageError as exc:
            LOGGER.warning("the queue could not read a project", extra={"project": project.id})
            gathered.errors[project.id] = str(exc)
    gathered.cycles.sort(key=lambda cycle: cycle.created_at or _EPOCH, reverse=True)
    gathered.work.sort(key=lambda item: item.updated_at or _EPOCH, reverse=True)
    gathered.questions.sort(key=lambda question: question.created_at or _EPOCH, reverse=True)
    return gathered


@bp.route("/")
@requires_login
def index() -> str:
    """Render the platform queue.

    :returns: The page.
    """
    return render_template("queue/index.html", queue=platform_queue(visible_projects()))


def _epoch() -> object:
    """Return the earliest aware time, for a sort that meets a missing timestamp.

    :returns: The time.
    """
    import datetime as dt

    return dt.datetime.min.replace(tzinfo=dt.UTC)


_EPOCH = _epoch()
