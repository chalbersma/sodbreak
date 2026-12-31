"""The work queue: a JQL query in front, a lease behind.

Jira owns what the work is. The record store owns who is working on it. Keeping those two
apart matters, because a Jira status is a board owner's label and a lease is a concurrency
primitive. Writing the lease back into Jira would overload the board with platform state.

The lease is the whole point of this module. Two workers reading one JQL query see one
issue, so something has to break the tie. :meth:`WorkQueue.claim` breaks it with a
compare-and-set write through :meth:`~sodbreak.storage.base.RecordStore.put_if_unchanged`.
The loser gets ``False`` back and moves to the next issue. No lock service is involved.

A lease carries an expiry, so a crashed worker releases its issue. A long Act run outlives
one lease period, so :meth:`WorkQueue.renew` extends the claim rather than reacquiring it.
Reacquiring would open a window for a second worker between the release and the claim.

One property is deliberate and worth stating. :meth:`WorkQueue.refresh` never overwrites
the sodbreak status or the lease of an issue it already knows. A Jira refresh updates the
text, the labels, and the Jira status only. Otherwise every poll would drop a live lease.

A start delay holds a new issue back from every claim. :meth:`WorkQueue.claim` is the gate,
because the web process reaches it too. The clock runs from the time Jira created the issue,
so an edit does not extend the wait. A person starts one issue early, and
:meth:`WorkQueue.refresh` leaves that choice alone.

The ``sb:wait`` label holds an issue back with no clock. The same claim gate reads it, and a
person releases one run from the work page. See :meth:`~sodbreak.models.work.WorkItem
.is_waiting` for why the release covers one run rather than every run.
"""

from __future__ import annotations

import datetime as dt
import os
import socket
from dataclasses import dataclass
from typing import TYPE_CHECKING

from sodbreak.models.work import Lease, WorkItem, WorkItemStatus
from sodbreak.storage.base import Record, RecordKind
from sodbreak.storage.keys import work_key

if TYPE_CHECKING:  # pragma: no cover - import only for the type checker
    from sodbreak.config import Settings
    from sodbreak.jira.client import JiraClient
    from sodbreak.storage.base import RecordStore

__all__ = [
    "RESET_FLAGS",
    "WorkQueue",
    "clear_reset_flags",
    "record_branch",
    "record_branch_tips",
    "work_record",
    "worker_id",
]

#: The fields that ask one cycle to move the work branch before it starts. Each one applies
#: to one cycle, so each one clears as soon as the move runs.
RESET_FLAGS = ("refresh_from_origin", "discard_commits")


def work_record(item: WorkItem, *, version: int) -> Record:
    """Build the record that holds one work item.

    The status goes on the record as well as in the payload, which puts the item in the
    status index. The queue views and the dashboard read that index rather than scanning
    the table.

    This is a module function rather than a method, because two writers build this record.
    The worker writes it through :class:`WorkQueue`, and the web process writes it through
    :class:`~sodbreak.web.writer.StoreWriter` when a person requeues a failed item. Two
    copies of the shape would drift, and the status field is the one that would hurt. An
    item written without it leaves the index, so it would vanish from every queue page
    while still sitting in the table.

    :param item: The work item.
    :param version: The version to write.
    :returns: The record.
    """
    pk, sk = work_key(item.key)
    return Record(
        pk=pk,
        sk=sk,
        kind=RecordKind.WORK,
        data=item.model_dump(mode="json"),
        status=item.status.value,
        version=version,
    )


def clear_reset_flags(records: RecordStore, issue_key: str) -> WorkItem | None:
    """Clear both branch reset flags on one stored work item.

    The engine calls this the moment it carries out the reset, which is what keeps the
    request to one cycle. :meth:`WorkQueue.set_status` clears the same two fields when the
    lease drops, as a second line of defence for a cycle that never reached a workspace.

    Clearing at the reset rather than at the claim is deliberate. A cycle that died before
    it built a workspace carried out no reset, so it has to keep the request.

    This is a module function rather than a method, because the engine holds a record store
    and no queue. It is a read, a copy, and a conditional write, so a lost race leaves the
    stored item alone and this returns ``None``.

    :param records: The record store.
    :param issue_key: The Jira issue key.
    :returns: The item with both flags clear, or ``None`` when the store holds no such item,
        the flags were already clear, or another writer got there first.
    """
    pk, sk = work_key(issue_key)
    record = records.get(pk, sk)
    if record is None:
        return None
    item = WorkItem.model_validate(record.data)
    if not any(getattr(item, flag) for flag in RESET_FLAGS):
        return None
    cleared = item.model_copy(update=dict.fromkeys(RESET_FLAGS, False) | {"updated_at": _now()})
    if not records.put_if_unchanged(
        work_record(cleared, version=record.version + 1), record.version
    ):
        return None
    return cleared


def _update_item(records: RecordStore, issue_key: str, **changes: object) -> WorkItem | None:
    """Rewrite a few fields of one stored work item, under a conditional write.

    The engine and the summary channel hold a record store and no queue, and each has one
    small fact to put on the item. A read, a copy, and a conditional write keep a lost race
    from clobbering a lease somebody else just took.

    :param records: The record store.
    :param issue_key: The Jira issue key.
    :param changes: The fields to replace.
    :returns: The updated item, or ``None`` when the store holds no such item or another
        writer got there first.
    """
    pk, sk = work_key(issue_key)
    record = records.get(pk, sk)
    if record is None:
        return None
    item = WorkItem.model_validate(record.data)
    updated = item.model_copy(update={**changes, "updated_at": _now()})
    if not records.put_if_unchanged(
        work_record(updated, version=record.version + 1), record.version
    ):
        return None
    return updated


def record_branch(records: RecordStore, issue_key: str, branch: str) -> WorkItem | None:
    """Write the branch a cycle actually worked on back onto the item.

    The claim names ``{prefix}{key}/default``, and the workspace may answer with the bare
    legacy branch instead, because git cannot hold both. The item has to say which one the
    pull request and the next cycle use, so the engine records the answer here.

    :param records: The record store.
    :param issue_key: The Jira issue key.
    :param branch: The branch the workspace is on.
    :returns: The updated item, or ``None`` when nothing changed or the write lost.
    """
    return _update_item(records, issue_key, branch=branch)


def record_branch_tips(
    records: RecordStore, issue_key: str, tips: dict[str, str]
) -> WorkItem | None:
    """Write the commit each branch of the issue points at, as the last gather saw them.

    :param records: The record store.
    :param issue_key: The Jira issue key.
    :param tips: Branch name to tip sha.
    :returns: The updated item, or ``None`` when the store holds no item or the write lost.
    """
    return _update_item(records, issue_key, branch_tips=dict(tips))


def worker_id() -> str:
    """Build an identifier for this worker process.

    The host name and the process id are enough. Two pods never share both, and the value
    reads well in a log line and in the web UI.

    :returns: The worker id.
    """
    return f"{socket.gethostname()}-{os.getpid()}"


def _now() -> dt.datetime:
    """Return the current time, with a zone attached.

    ``time-machine`` patches this call in the tests, so the lease tests need no injected
    clock.

    :returns: The current UTC time.
    """
    return dt.datetime.now(tz=dt.UTC)


@dataclass(slots=True)
class WorkQueue:
    """Hand one Jira issue at a time to one worker.

    :ivar client: The Jira client.
    :ivar records: The record store that holds the lease.
    :ivar lease_seconds: How long one claim holds.
    :ivar owner: This worker's id.
    :ivar branch_prefix: The work branch prefix, from ``forge.branch_prefix``.
    :ivar start_delay_seconds: How long a new issue waits after Jira created it. ``0``
        starts work on the next poll. The default is ``0`` rather than the configured
        21600, because a caller that builds the queue by hand asks for no delay.
    :ivar project_id: The project this queue feeds. Every item the refresh writes carries
        it, because the work key alone names no project.
    """

    client: JiraClient
    records: RecordStore
    lease_seconds: int = 3600
    owner: str = ""
    branch_prefix: str = "sodbreak/"
    start_delay_seconds: int = 0
    project_id: str = ""

    def __post_init__(self) -> None:
        """Fill in the owner when the caller left it empty."""
        if not self.owner:
            self.owner = worker_id()

    @classmethod
    def from_settings(
        cls,
        settings: Settings,
        *,
        client: JiraClient,
        records: RecordStore,
        owner: str = "",
    ) -> WorkQueue:
        """Build the queue from the resolved settings.

        :param settings: The resolved settings.
        :param client: The Jira client.
        :param records: The record store.
        :param owner: This worker's id. Empty derives one.
        :returns: The queue.
        """
        return cls(
            client=client,
            records=records,
            lease_seconds=settings.jira.lease_seconds,
            owner=owner,
            branch_prefix=settings.forge.branch_prefix,
            start_delay_seconds=settings.jira.start_delay_seconds,
            project_id=settings.project.id,
        )

    def stored(self, issue_key: str) -> tuple[WorkItem, int] | None:
        """Read what the store holds for one issue.

        :param issue_key: The Jira issue key.
        :returns: The work item and its record version, or None when the store holds
            nothing.
        """
        pk, sk = work_key(issue_key)
        record = self.records.get(pk, sk)
        if record is None:
            return None
        return WorkItem.model_validate(record.data), record.version

    def save(self, item: WorkItem, *, expected_version: int | None) -> bool:
        """Write one work item, only if nobody changed it first.

        :param item: The work item to write.
        :param expected_version: The version the stored record must carry, or ``None`` to
            require that no record exists.
        :returns: True on success. False when another writer got there first.
        """
        next_version = 0 if expected_version is None else expected_version + 1
        updated = item.model_copy(update={"updated_at": _now()})
        return self.records.put_if_unchanged(
            work_record(updated, version=next_version), expected_version
        )

    def refresh(self, jql: str | None = None, *, max_issues: int | None = None) -> list[WorkItem]:
        """Read the query and write what Jira says into the store.

        An issue the store already knows keeps its sodbreak status, its lease, its branch,
        and its cycle history. Only the Jira side of the item changes. A refresh that
        overwrote the lease would drop a live claim on every poll.

        ``skip_start_delay`` stays out of the merge below for the same reason, and so does
        ``skip_wait_label``. A person sets either flag to release one issue, and a refresh
        runs on every poll, so merging one would put the issue back on hold seconds later.
        The merge is an allowlist rather than a denylist, so a new field is held by default
        and reaching Jira for one is a decision somebody has to write down.

        Sprint membership costs one extra query per refresh, through
        :meth:`~sodbreak.jira.client.JiraClient.active_sprint_keys`. It runs once for the
        whole refresh rather than once per issue, and a board that runs no sprint answers it
        with an empty set rather than an error.

        The work query runs first and the sprint query second. The work query is the one
        that matters, and a refresh that asked about sprints before asking for work would
        put a decorative value ahead of the queue itself.

        :param jql: The query. ``None`` composes one from ``jira.epic``.
        :param max_issues: Stop after this many issues.
        :returns: The items the query matched, as the store now holds them.
        """
        found: list[WorkItem] = []
        issues = list(self.client.search(jql, max_issues=max_issues))
        in_sprint = self.client.active_sprint_keys()
        for issue in issues:
            fresh = self.client.work_item(issue).model_copy(
                update={
                    "in_active_sprint": issue.get("key") in in_sprint,
                    "project_id": self.project_id,
                }
            )
            held = self.stored(fresh.key)
            if held is None:
                self.save(fresh, expected_version=None)
                found.append(fresh)
                continue
            item, version = held
            merged = item.model_copy(
                update={
                    # The project is stamped on every refresh, so a record an older build
                    # wrote picks it up on the next poll with no migration.
                    "project_id": self.project_id or item.project_id,
                    "in_active_sprint": fresh.in_active_sprint,
                    "summary": fresh.summary,
                    "description": fresh.description,
                    "issue_type": fresh.issue_type,
                    "priority": fresh.priority,
                    "labels": fresh.labels,
                    "url": fresh.url,
                    "jira_status": fresh.jira_status,
                    "status_category": fresh.status_category,
                    "parent_key": fresh.parent_key,
                    "jira_created_at": fresh.jira_created_at,
                    "jira_updated_at": fresh.jira_updated_at,
                    "resolved_at": fresh.resolved_at,
                }
            )
            self.save(merged, expected_version=version)
            found.append(merged)
        return found

    def claim(self, issue_key: str) -> WorkItem | None:
        """Take the lease on one issue.

        This is the gate for the start delay, not :meth:`next_item`. The web process and a
        second worker both reach this method, so a check in the poll loop alone would leave
        those paths open.

        :param issue_key: The Jira issue key.
        :returns: The leased item, or None when the item is unclaimable, the start delay
            still holds it, the ``sb:wait`` label holds it, or another worker won the race.
        """
        held = self.stored(issue_key)
        if held is None:
            return None
        item, version = held
        now = _now()
        if not self._may_run(item, now):
            return None
        leased = item.model_copy(
            update={
                "status": WorkItemStatus.LEASED,
                "lease": Lease(
                    owner=self.owner,
                    acquired_at=now,
                    expires_at=now + dt.timedelta(seconds=self.lease_seconds),
                ),
                "branch": item.branch or item.branch_name(self.branch_prefix),
            }
        )
        if not self.save(leased, expected_version=version):
            return None
        return leased

    def _may_run(self, item: WorkItem, now: dt.datetime) -> bool:
        """Report whether anything holds one item back from a claim.

        Three separate questions, and this is the one place that asks all three. Each one
        has its own cause and its own cure, so the models keep them apart. A caller deciding
        whether to run needs the conjunction, and two copies of it would drift.

        :param item: The stored work item.
        :param now: The current time.
        :returns: True when a worker may take the item.
        """
        return (
            item.is_claimable(now)
            and not item.is_held(now, self.start_delay_seconds)
            and not item.is_waiting()
        )

    def next_item(self, jql: str | None = None) -> WorkItem | None:
        """Refresh the queue and claim the first issue this worker can take.

        :param jql: The query. ``None`` composes one from ``jira.epic``.
        :returns: The leased item, or None when nothing is claimable.
        """
        for item in self.refresh(jql):
            if not self._may_run(item, _now()):
                continue
            claimed = self.claim(item.key)
            if claimed is not None:
                return claimed
        return None

    def renew(self, issue_key: str) -> WorkItem | None:
        """Extend this worker's lease on one issue.

        :param issue_key: The Jira issue key.
        :returns: The item with the later expiry, or None when this worker no longer holds
            the lease.
        """
        held = self.stored(issue_key)
        if held is None:
            return None
        item, version = held
        if item.lease is None or item.lease.owner != self.owner:
            return None
        renewed = item.model_copy(update={"lease": item.lease.renewed(_now(), self.lease_seconds)})
        if not self.save(renewed, expected_version=version):
            return None
        return renewed

    def set_status(
        self,
        issue_key: str,
        status: WorkItemStatus,
        *,
        release: bool = False,
        cycle_id: str | None = None,
    ) -> WorkItem | None:
        """Move one issue to a new sodbreak status.

        A released item also loses its token multiplier. That value raises the cycle token
        ceiling for one attempt, and the attempt is over once the lease drops. Leaving it
        set would raise the ceiling for every later cycle, which is a standing spend rise
        that nobody asked for.

        A released item loses both branch reset flags for the same reason. Each one moves
        the work branch before the cycle starts, and the origin discard throws every commit
        on the branch away. A person asked for that once, for one attempt. Leaving either
        set would move the branch again at the moment a later cycle started.

        A released item loses its ``sb:wait`` release too. That release covers one run, and
        the run is over once the lease drops. The label is still on the issue, so the item
        returns to waiting, which is what a person who labelled it asked for. A blocked item
        keeps the release, because it keeps its lease and the same run resumes.

        This is the second line of defence rather than the first.
        :func:`clear_reset_flags` clears both the moment the reset runs, so an item that
        reached a workspace comes here with both already false. This covers a cycle that
        failed before it built one.

        A blocked item keeps its ceiling, because it keeps its lease. The same cycle
        resumes after a person answers, and it needs the ceiling it started with. It keeps
        no reset flag, because :func:`clear_reset_flags` already cleared both.

        :param issue_key: The Jira issue key.
        :param status: The new status.
        :param release: Drop the lease as well. A finished item needs no claim.
        :param cycle_id: A cycle id to add to the item's history.
        :returns: The updated item, or None when the write lost a race or the item is
            absent.
        """
        held = self.stored(issue_key)
        if held is None:
            return None
        item, version = held
        changes: dict[str, object] = {"status": status}
        if release:
            changes["lease"] = None
            changes["token_multiplier"] = None
            changes["skip_wait_label"] = False
            changes.update(dict.fromkeys(RESET_FLAGS, False))
        if cycle_id is not None and cycle_id not in item.cycle_ids:
            changes["cycle_ids"] = [*item.cycle_ids, cycle_id]
        updated = item.model_copy(update=changes)
        if not self.save(updated, expected_version=version):
            return None
        return updated

    def record_errand(
        self, issue_key: str, *, report_key: str = "", filed: list[str] | None = None
    ) -> WorkItem | None:
        """Write what one errand produced onto its work item.

        This is a second write rather than part of :meth:`set_status`, because the two
        answer different questions. The status says whether the run finished. These two
        fields say what it left behind, and only an errand leaves either. Folding them into
        the status write would put an ``sb:ops`` shaped argument on the method every cycle
        calls.

        Both arguments are additive. A planning issue that a person re-runs keeps the issues
        the earlier run filed, because those issues exist on the board whatever the later run
        does. The report key is replaced rather than appended, so the page shows the newest
        report, and the earlier one stays in the blob store under its own run id. See
        :func:`~sodbreak.storage.keys.report_blob_key`.

        :param issue_key: The Jira issue key.
        :param report_key: The blob key of the markdown the run wrote. Empty changes nothing.
        :param filed: The Jira issues the run filed. ``None`` changes nothing.
        :returns: The updated item, or None when the write lost a race or the item is absent.
        """
        held = self.stored(issue_key)
        if held is None:
            return None
        item, version = held
        changes: dict[str, object] = {}
        if report_key:
            changes["report_key"] = report_key
        if filed:
            fresh = [key for key in filed if key not in item.filed_keys]
            changes["filed_keys"] = [*item.filed_keys, *fresh]
        if not changes:
            return item
        updated = item.model_copy(update=changes)
        if not self.save(updated, expected_version=version):
            return None
        return updated

    def claimable(self, *, limit: int | None = None) -> list[WorkItem]:
        """Read every queued item a worker may claim now, oldest first.

        The dispatcher reads this to start one Job per item. It claims nothing, because the
        Job claims through :meth:`claim` when it starts, and the conditional write there is
        what keeps two Jobs off one issue. The start delay, the ``sb:wait`` label, and the
        lease are the same three questions :meth:`claim` asks.

        :param limit: Stop after this many queued items, before the gate applies.
        :returns: The items, oldest first, so the longest waiting issue starts first.
        """
        now = _now()
        items = list(self.by_status(WorkItemStatus.QUEUED, limit=limit))
        items.sort(key=lambda item: item.jira_created_at or now)
        return [item for item in items if self._may_run(item, now)]

    def release(self, issue_key: str) -> WorkItem | None:
        """Give one issue back to the queue.

        A worker calls this when it stops early and the work is not finished.

        :param issue_key: The Jira issue key.
        :returns: The updated item, or None when the write lost a race.
        """
        return self.set_status(issue_key, WorkItemStatus.QUEUED, release=True)

    def by_status(self, status: WorkItemStatus, *, limit: int | None = None) -> list[WorkItem]:
        """Read every work item of this project carrying one status, newest first.

        The status index is shared by every project, so a queue bound to one project drops
        the items of the others here. A queue bound to no project reads them all, which is
        what a store-wide supervisor wants. An item an older build wrote without a project
        stays visible to every queue, because the next refresh stamps it and dropping it in
        the meantime would hide a live lease.

        :param status: The status to read.
        :param limit: Stop after this many items, before the project filter applies.
        :returns: The items, newest first.
        """
        records = self.records.query_status(status.value, limit=limit)
        items = [
            WorkItem.model_validate(record.data)
            for record in records
            if record.kind is RecordKind.WORK
        ]
        if not self.project_id:
            return items
        return [item for item in items if item.project_id in ("", self.project_id)]

    def expired(self, *, limit: int | None = None) -> list[WorkItem]:
        """Read every leased or running item whose lease has lapsed.

        A supervisor calls this to recover the work a crashed worker left behind. A worker
        that dies between the claim and the first stage leaves its item ``leased``; one that
        dies mid-cycle leaves it ``running``. Either way the lapsed lease is the only sign,
        so both statuses are read.

        :param limit: Stop after this many items of each status.
        :returns: The items with a lapsed lease.
        """
        now = _now()
        return [
            item
            for status in (WorkItemStatus.LEASED, WorkItemStatus.RUNNING)
            for item in self.by_status(status, limit=limit)
            if item.lease is not None and item.lease.is_expired(now)
        ]
