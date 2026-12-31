"""The planner's view of the branch.

A rerun on an unreset branch planned the whole feature again, because the planner read the
issue alone. These tests pin what the brief carries and what it leaves out.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path

from sodbreak.forges.workspace import Commit, GitError, Workspace
from sodbreak.loop.briefing import BRIEF_DIFF_CHARS, BRIEF_RUNS, brief_for, earlier_runs
from sodbreak.models.cycle import Stage, StageRecord, StageStatus
from sodbreak.models.work import BranchBrief, EarlierRun, WorkItem
from sodbreak.storage.base import Record, RecordKind
from sodbreak.storage.keys import stage_key
from sodbreak.storage.memory import MemoryBlobStore, MemoryRecordStore

ISSUE = "SOD-412"


@dataclass
class FakeGit:
    """A workspace manager that answers from lists."""

    subjects: list[str] = field(default_factory=list)
    paths: list[str] = field(default_factory=list)
    patch: str = ""
    broken: bool = False

    def commits(self, workspace: Workspace) -> list[Commit]:
        if self.broken:
            raise GitError("the mirror is gone")
        return [Commit(sha="a" * 7 + str(i), subject=s) for i, s in enumerate(self.subjects)]

    def changed_files(self, workspace: Workspace) -> list[str]:
        return list(self.paths)

    def diff(self, workspace: Workspace) -> str:
        return self.patch


def workspace() -> Workspace:
    return Workspace(path=Path("/tmp/wt"), branch="sodbreak/sod-412", name=ISSUE)


def item(*cycle_ids: str) -> WorkItem:
    return WorkItem(key=ISSUE, summary="Add the sink", cycle_ids=list(cycle_ids))


def put_act(
    records: MemoryRecordStore,
    cycle_id: str,
    *,
    status: StageStatus = StageStatus.FAILED,
    summary: str = "1/7 steps",
    error: str | None = "a plan step failed",
    transcript: str = "",
) -> None:
    """Write an Improve record and an Act record the way the engine does."""
    for index, stage in enumerate((Stage.IMPROVE, Stage.ACT)):
        record = StageRecord(
            cycle_id=cycle_id,
            index=index,
            stage=stage,
            status=StageStatus.DONE if stage is Stage.IMPROVE else status,
            summary=summary if stage is Stage.ACT else "8/8",
            error=error if stage is Stage.ACT else None,
            blob_keys={"transcript": transcript} if transcript and stage is Stage.ACT else {},
        )
        pk, sk = stage_key(cycle_id, index, str(stage))
        data = record.model_dump(mode="json")
        records.put(Record(pk=pk, sk=sk, kind=RecordKind.STAGE, data=data))


def result_transcript(*, summary: str, unfinished: str, steps: dict[str, str]) -> str:
    events = [
        {"type": "brief", "at": "2026-12-31T03:09:53Z", "payload": {"steps": list(steps)}},
        "not json at all",
        {
            "type": "result",
            "at": "2026-12-31T03:11:03Z",
            "payload": {
                "summary": summary,
                "unfinished": unfinished,
                "steps": steps,
            },
        },
    ]
    return "\n".join(e if isinstance(e, str) else json.dumps(e) for e in events)


class TestTheBranchHalf:
    def test_a_fresh_branch_with_no_runs_is_nothing(self) -> None:
        """The common case must cost the prompt nothing."""
        found = brief_for(
            git=FakeGit(),
            workspace=workspace(),
            records=MemoryRecordStore(),
            blobs=None,
            work_item=item(),
            cycle_id="cy-2",
        )
        assert found is None

    def test_no_issue_is_nothing(self) -> None:
        found = brief_for(
            git=FakeGit(subjects=["x"]),
            workspace=workspace(),
            records=None,
            blobs=None,
            work_item=None,
            cycle_id="cy-2",
        )
        assert found is None

    def test_the_commits_files_and_diff_are_carried(self) -> None:
        git = FakeGit(
            subjects=["feat: add the model", "feat: add the api"],
            paths=["a.py", "b.py"],
            patch="diff --git a/a.py b/a.py\n+x\n",
        )
        found = brief_for(
            git=git,
            workspace=workspace(),
            records=None,
            blobs=None,
            work_item=item(),
            cycle_id="cy-2",
        )
        assert found is not None
        assert found.branch == "sodbreak/sod-412"
        assert found.commits == ["feat: add the model", "feat: add the api"]
        assert found.files == ["a.py", "b.py"]
        assert found.diff.startswith("diff --git")
        assert found.diff_truncated is False

    def test_a_long_diff_is_cut_and_says_so(self) -> None:
        git = FakeGit(subjects=["one"], paths=["a.py"], patch="x" * (BRIEF_DIFF_CHARS + 50))
        found = brief_for(
            git=git,
            workspace=workspace(),
            records=None,
            blobs=None,
            work_item=item(),
            cycle_id="cy-2",
        )
        assert found is not None
        assert len(found.diff) == BRIEF_DIFF_CHARS
        assert found.diff_truncated is True
        assert "The diff was cut here" in found.sections()["diff"]

    def test_a_git_failure_leaves_the_runs(self) -> None:
        """The planner still reads the earlier reports when the mirror is gone."""
        records = MemoryRecordStore()
        put_act(records, "cy-1")
        found = brief_for(
            git=FakeGit(broken=True),
            workspace=workspace(),
            records=records,
            blobs=None,
            work_item=item("cy-1"),
            cycle_id="cy-2",
        )
        assert found is not None
        assert found.commits == []
        assert [run.cycle_id for run in found.runs] == ["cy-1"]

    def test_no_git_still_reads_the_runs(self) -> None:
        records = MemoryRecordStore()
        put_act(records, "cy-1")
        found = brief_for(
            git=None,
            workspace=None,
            records=records,
            blobs=None,
            work_item=item("cy-1"),
            cycle_id="cy-2",
        )
        assert found is not None
        assert found.branch == ""
        assert len(found.runs) == 1


class TestTheEarlierRuns:
    def test_the_stage_record_supplies_the_outline(self) -> None:
        records = MemoryRecordStore()
        put_act(records, "cy-1", summary="5/7 steps, 69 tool calls", error="a plan step failed")
        runs = earlier_runs(records, None, item("cy-1"), exclude="cy-2")
        assert len(runs) == 1
        assert runs[0].status == "failed"
        assert runs[0].summary == "5/7 steps, 69 tool calls"
        assert runs[0].error == "a plan step failed"
        assert runs[0].unfinished == ""

    def test_the_transcript_supplies_the_agents_words(self) -> None:
        records, blobs = MemoryRecordStore(), MemoryBlobStore()
        blobs.put_text(
            "t/cy-1.jsonl",
            result_transcript(
                summary="Documented the lifecycle.",
                unfinished="Revise the plan against the DynamoDB models.",
                steps={"step-1": "done", "step-2": "failed"},
            ),
        )
        put_act(records, "cy-1", transcript="t/cy-1.jsonl")
        runs = earlier_runs(records, blobs, item("cy-1"), exclude="cy-2")
        assert runs[0].account == "Documented the lifecycle."
        assert runs[0].unfinished == "Revise the plan against the DynamoDB models."
        assert runs[0].steps == {"step-1": "done", "step-2": "failed"}

    def test_a_missing_transcript_is_tolerated(self) -> None:
        records = MemoryRecordStore()
        put_act(records, "cy-1", transcript="t/gone.jsonl")
        runs = earlier_runs(records, MemoryBlobStore(), item("cy-1"), exclude="cy-2")
        assert runs[0].unfinished == ""

    def test_the_current_cycle_and_a_cycle_without_act_are_left_out(self) -> None:
        records = MemoryRecordStore()
        put_act(records, "cy-1")
        put_act(records, "cy-2")
        pk, sk = stage_key("cy-0", 0, "improve")
        records.put(
            Record(
                pk=pk,
                sk=sk,
                kind=RecordKind.STAGE,
                data=StageRecord(
                    cycle_id="cy-0",
                    index=0,
                    stage=Stage.IMPROVE,
                    status=StageStatus.FAILED,
                ).model_dump(mode="json"),
            )
        )
        runs = earlier_runs(records, None, item("cy-0", "cy-1", "cy-2"), exclude="cy-2")
        assert [run.cycle_id for run in runs] == ["cy-1"]

    def test_a_broken_stage_record_is_skipped(self) -> None:
        records = MemoryRecordStore()
        pk, sk = stage_key("cy-1", 1, "act")
        records.put(Record(pk=pk, sk=sk, kind=RecordKind.STAGE, data={"nonsense": True}))
        assert earlier_runs(records, None, item("cy-1"), exclude="cy-2") == []

    def test_only_the_newest_runs_are_kept(self) -> None:
        records = MemoryRecordStore()
        ids = [f"cy-{n}" for n in range(BRIEF_RUNS + 3)]
        for cycle_id in ids:
            put_act(records, cycle_id)
        runs = earlier_runs(records, None, item(*ids), exclude="cy-x")
        assert [run.cycle_id for run in runs] == ids[-BRIEF_RUNS:]


class TestTheRendering:
    def test_an_empty_section_says_so(self) -> None:
        sections = BranchBrief(runs=[EarlierRun(cycle_id="cy-1", status="failed")]).sections()
        assert "no commit" in sections["commits"]
        assert "no file" in sections["files"]
        assert "no diff" in sections["diff"]
        assert sections["branch"] == "the work branch"

    def test_a_run_renders_every_line_it_has(self) -> None:
        run = EarlierRun(
            cycle_id="cy-1",
            status="failed",
            summary="1/7 steps",
            error="a plan step failed",
            account="Documented the lifecycle.",
            unfinished="Revise the plan.",
            steps={"step-1": "done", "step-2": "failed"},
        )
        text = "\n".join(run.lines())
        assert text.startswith("- cycle `cy-1` failed: 1/7 steps")
        assert "error: a plan step failed" in text
        assert "steps: step-1 done, step-2 failed" in text
        assert "the agent said: Documented the lifecycle." in text
        assert "left undone: Revise the plan." in text

    def test_the_diff_renders_fenced(self) -> None:
        sections = BranchBrief(diff="+x\n").sections()
        assert sections["diff"] == "```diff\n+x\n```"
