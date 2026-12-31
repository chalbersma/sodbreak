"""The worker: the polling loop that turns queued issues into cycles.

:mod:`sodbreak.worker.runner` holds the loop for one project. It owns three jobs and
nothing else. It claims one issue, it runs one cycle, and it reports the outcome back to the
queue. :mod:`sodbreak.worker.fleet` holds one of those per enabled project and polls them in
turn, which is what ``sodbreak worker`` runs.

Every collaborator arrives already built, so neither loop holds construction logic. A test
passes a memory store, a ``TestModel`` registry, and a scripted stage runner, and the whole
loop runs with no network, no git, and no Jira.
"""

from __future__ import annotations

from sodbreak.worker.fleet import Worker
from sodbreak.worker.runner import ProjectWorker, UnitKind, WorkerReport, WorkerStop, WorkUnit

__all__ = ["ProjectWorker", "UnitKind", "WorkUnit", "Worker", "WorkerReport", "WorkerStop"]
