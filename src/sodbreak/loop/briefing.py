"""What the work branch already holds, as the planner reads it.

A cycle that keeps its branch inherits every commit an earlier cycle made. The Act agent
sees them, because it works in the worktree. The planner never did. It read the issue, the
scorecard, and the targets, and nothing else, so a rerun on an unreset branch planned the
whole feature again from the Jira text. The Act agent then landed on a branch that already
held the feature, found a plan that did not match the code, and marked the steps failed.
Six cycles on one issue did exactly that before anybody noticed.

This module is the fix. :func:`brief_for` builds a :class:`~sodbreak.models.work.BranchBrief`
from what the branch holds beyond the default branch, and from what each earlier Act run on
the issue reported. The Plan stage calls it on every cycle, and the brief renders into the
planning prompt whenever there is anything to tell. A first cycle on a fresh branch finds
nothing and the prompt carries nothing, so the common case costs nothing.

**The diff is capped.** A branch six cycles deep held a quarter of a megabyte of diff, and a
council of several members would read it several times over. :data:`BRIEF_DIFF_CHARS` cuts
it, and the brief says so, because the file list beside it is complete and the council can
plan from the list. The earlier runs are capped too, at :data:`BRIEF_RUNS`, newest kept.

**The earlier run's own words are the most useful line.** The Act agent writes an
``unfinished`` note for whoever runs next, and the transcript keeps it as the ``result``
event. The planner is that next reader, so the brief carries the note verbatim.

:var BRIEF_DIFF_CHARS: How much of the diff the brief carries.
:var BRIEF_RUNS: How many earlier runs the brief carries, newest kept.
"""

from __future__ import annotations

import json
import logging
from typing import TYPE_CHECKING

from pydantic import ValidationError

from sodbreak.forges.workspace import GitError
from sodbreak.models.cycle import Stage, StageRecord
from sodbreak.models.work import BranchBrief, EarlierRun
from sodbreak.storage.base import RecordKind, StorageError
from sodbreak.storage.keys import cycle_key, stage_prefix

if TYPE_CHECKING:  # pragma: no cover - import only for the type checker
    from sodbreak.forges.workspace import Workspace, WorkspaceManager
    from sodbreak.models.work import WorkItem
    from sodbreak.storage.base import BlobStore, RecordStore

__all__ = ["BRIEF_DIFF_CHARS", "BRIEF_RUNS", "brief_for", "earlier_runs"]

LOGGER = logging.getLogger(__name__)

#: How much of the diff the brief carries. The file list beside it is always complete.
BRIEF_DIFF_CHARS = 12_000

#: How many earlier runs the brief carries. The newest are kept, because the latest report
#: describes the branch as it is now.
BRIEF_RUNS = 5


def brief_for(
    *,
    git: WorkspaceManager | None,
    workspace: Workspace | None,
    records: RecordStore | None,
    blobs: BlobStore | None,
    work_item: WorkItem | None,
    cycle_id: str,
) -> BranchBrief | None:
    """Build the planner's view of the branch, or nothing when there is nothing to tell.

    A git failure is logged and the brief goes on without the branch. The planner then
    reads the earlier runs alone, which is still more than it read before. A missing store
    or a cycle with no issue skips its half the same way.

    :param git: The workspace manager, or ``None`` when the cycle has no git.
    :param workspace: The worktree the cycle works in, or ``None``.
    :param records: The record store, or ``None``.
    :param blobs: The blob store the transcripts sit in, or ``None``.
    :param work_item: The Jira issue, or ``None`` for a framework cycle.
    :param cycle_id: The cycle being planned, which is left out of the earlier runs.
    :returns: The brief, or ``None`` when the branch holds nothing and no earlier run exists.
    """
    if work_item is None:
        return None
    brief = BranchBrief(branch="" if workspace is None else workspace.branch)
    if git is not None and workspace is not None:
        try:
            brief.commits = [commit.subject for commit in git.commits(workspace)]
            if brief.commits:
                brief.files = git.changed_files(workspace)
                diff = git.diff(workspace)
                brief.diff_truncated = len(diff) > BRIEF_DIFF_CHARS
                brief.diff = diff[:BRIEF_DIFF_CHARS]
        except GitError as exc:
            LOGGER.warning(
                "the branch could not be read for the planner brief, so the plan reads "
                "the earlier runs alone",
                extra={"issue": work_item.key, "reason": str(exc)},
            )
    if records is not None:
        brief.runs = earlier_runs(records, blobs, work_item, exclude=cycle_id)
    return None if brief.is_empty() else brief


def earlier_runs(
    records: RecordStore,
    blobs: BlobStore | None,
    work_item: WorkItem,
    *,
    exclude: str,
) -> list[EarlierRun]:
    """Read what each earlier Act run on the issue reported, oldest first.

    The work item lists its cycles in the order they released, so the order here is the
    order the branch grew in. A cycle that never reached Act, such as one that failed in
    Improve, contributes nothing. A stage record that no longer validates is skipped
    rather than failing the plan.

    :param records: The record store.
    :param blobs: The blob store the transcripts sit in, or ``None`` to skip them.
    :param work_item: The Jira issue.
    :param exclude: The cycle being planned.
    :returns: At most :data:`BRIEF_RUNS` runs, newest kept.
    """
    runs: list[EarlierRun] = []
    for cycle_id in work_item.cycle_ids:
        if cycle_id == exclude:
            continue
        act = _act_record(records, cycle_id)
        if act is None:
            continue
        run = EarlierRun(
            cycle_id=cycle_id,
            status=act.status.value,
            summary=act.summary,
            error=act.error or "",
        )
        key = act.blob_keys.get("transcript", "")
        if blobs is not None and key:
            _read_report(run, blobs, key)
        runs.append(run)
    return runs[-BRIEF_RUNS:]


def _act_record(records: RecordStore, cycle_id: str) -> StageRecord | None:
    """Read the last Act stage record one cycle wrote.

    :param records: The record store.
    :param cycle_id: The cycle.
    :returns: The record, or ``None`` when the cycle never reached Act.
    """
    pk, _ = cycle_key(cycle_id)
    found: StageRecord | None = None
    for record in records.query(pk, sk_prefix=stage_prefix()):
        if record.kind is not RecordKind.STAGE:
            continue
        try:
            stage = StageRecord.model_validate(record.data)
        except ValidationError:
            continue
        if stage.stage is Stage.ACT:
            found = stage
    return found


def _read_report(run: EarlierRun, blobs: BlobStore, key: str) -> None:
    """Fill the run from the ``result`` event of its Act transcript.

    :param run: The run to fill.
    :param blobs: The blob store.
    :param key: The transcript key.
    """
    try:
        text = blobs.get_text(key)
    except StorageError as exc:
        LOGGER.debug("an Act transcript is unreadable", extra={"key": key, "reason": str(exc)})
        return
    for line in text.splitlines():
        try:
            event = json.loads(line)
        except ValueError:
            continue
        if not isinstance(event, dict) or event.get("type") != "result":
            continue
        payload = event.get("payload") or {}
        if not isinstance(payload, dict):
            continue
        run.account = str(payload.get("summary") or "")
        run.unfinished = str(payload.get("unfinished") or "")
        steps = payload.get("steps") or {}
        if isinstance(steps, dict):
            run.steps = {str(step): str(state) for step, state in steps.items()}
