"""The worker: the polling loop that turns queued issues into cycles.

:mod:`sodbreak.worker.runner` holds the loop. It owns three jobs and nothing else. It
claims one issue, it runs one cycle, and it reports the outcome back to the queue.

Every collaborator arrives already built, so the loop holds no construction logic. A test
passes a memory store, a ``TestModel`` registry, and a scripted stage runner, and the whole
loop runs with no network, no git, and no Jira.
"""

from __future__ import annotations

from sodbreak.worker.runner import Worker, WorkerReport, WorkerStop

__all__ = ["Worker", "WorkerReport", "WorkerStop"]
