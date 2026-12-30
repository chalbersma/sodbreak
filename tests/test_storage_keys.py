"""Tests for the single table key design.

Two properties carry real weight here. A stage key must sort into run order, and a ballot
key must sort into round order. Both rely on a zero padded number, and both would break
silently at ten items. So each one gets a test that reaches past nine.
"""

from __future__ import annotations

import pytest

from sodbreak.storage import keys


class TestPartitions:
    """Each partition groups the records one reader wants together."""

    def test_the_project_record_sits_under_the_project_partition(self) -> None:
        assert keys.project_key("sodbreak") == ("PROJECT#sodbreak", "META")

    def test_a_target_state_shares_the_project_partition(self) -> None:
        project, _ = keys.project_key("sodbreak")
        partition, sort = keys.target_state_key("sodbreak", "zen-explicit")
        assert partition == project
        assert sort == "TARGET#zen-explicit"

    def test_the_cycle_record_sits_under_the_cycle_partition(self) -> None:
        assert keys.cycle_key("cy-1") == ("CYCLE#cy-1", "META")

    @pytest.mark.parametrize(
        "builder",
        [
            lambda: keys.stage_key("cy-1", 0, "improve"),
            lambda: keys.verdict_key("cy-1", "zen-explicit"),
            lambda: keys.plan_key("cy-1"),
        ],
    )
    def test_every_cycle_record_shares_one_partition(self, builder) -> None:
        cycle, _ = keys.cycle_key("cy-1")
        assert builder()[0] == cycle

    def test_the_council_record_sits_under_the_council_partition(self) -> None:
        assert keys.council_key("c-1") == ("COUNCIL#c-1", "META")

    def test_a_ballot_shares_the_council_partition(self) -> None:
        council, _ = keys.council_key("c-1")
        assert keys.ballot_key("c-1", 1, "m-1")[0] == council

    def test_the_work_record_sits_under_the_work_partition(self) -> None:
        assert keys.work_key("SOD-412") == ("WORK#SOD-412", "META")

    def test_a_question_shares_the_work_partition(self) -> None:
        work, _ = keys.work_key("SOD-412")
        partition, sort = keys.question_key("SOD-412", "q-1")
        assert partition == work
        assert sort == "QUESTION#q-1"

    def test_a_summary_shares_the_work_partition(self) -> None:
        work, _ = keys.work_key("SOD-412")
        partition, sort = keys.summary_key("SOD-412", "2026-W52")
        assert partition == work
        assert sort == "SUMMARY#2026-W52"

    def test_every_worker_shares_one_partition(self) -> None:
        """So one query returns every worker, which is what a page header reads."""
        first = keys.worker_key("box-a-1")
        second = keys.worker_key("box-b-2")
        assert first[0] == second[0] == keys.WORKER_PARTITION
        assert first[1] != second[1]

    def test_a_worker_heartbeat_names_the_worker_in_its_sort_key(self) -> None:
        assert keys.worker_key("box-1234") == ("WORKER", "WORKER#box-1234")

    def test_the_project_configuration_sits_beside_the_project_record(self) -> None:
        """A sibling sort key, so an owner's edit never races the engine's META write."""
        project, meta = keys.project_key("sodbreak")
        partition, sort = keys.project_config_key("sodbreak")
        assert partition == project
        assert sort == keys.PROJECT_CONFIG
        assert sort != meta

    @pytest.mark.parametrize(
        "builder",
        [
            lambda: keys.project_secret_key("sodbreak", "JIRA_TOKEN"),
            lambda: keys.target_override_key("sodbreak", "zen-explicit"),
        ],
    )
    def test_a_secret_and_an_override_share_the_project_partition(self, builder) -> None:
        project, _ = keys.project_key("sodbreak")
        assert builder()[0] == project

    def test_a_user_is_its_own_partition(self) -> None:
        assert keys.user_key("you@example.com") == ("USER#you@example.com", "META")

    def test_a_session_and_a_token_share_the_user_partition(self) -> None:
        user, _ = keys.user_key("you@example.com")
        assert keys.session_key("you@example.com", "s-1") == (user, "SESSION#s-1")
        assert keys.api_token_key("you@example.com", "j-1") == (user, "TOKEN#j-1")

    def test_a_rejection_shares_the_work_partition(self) -> None:
        work, _ = keys.work_key("SOD-412")
        assert keys.rejection_key("SOD-412", "cy-1") == (work, "REJECTION#cy-1")


class TestSortOrder:
    """A prefix query has to return run order, not alphabetical order."""

    def test_a_stage_key_pads_its_index(self) -> None:
        assert keys.stage_key("cy-1", 2, "act")[1] == "STAGE#02#act"

    def test_the_stages_sort_into_run_order(self) -> None:
        names = ["improve", "plan", "act", "observe"]
        sorts = [keys.stage_key("cy-1", index, name)[1] for index, name in enumerate(names)]
        assert sorted(sorts) == sorts

    def test_a_stage_index_past_nine_still_sorts(self) -> None:
        early = keys.stage_key("cy-1", 9, "act")[1]
        late = keys.stage_key("cy-1", 10, "act")[1]
        assert early < late

    def test_a_ballot_key_pads_its_round(self) -> None:
        assert keys.ballot_key("c-1", 2, "m-3")[1] == "BALLOT#02#m-3"

    def test_a_ballot_round_past_nine_still_sorts(self) -> None:
        early = keys.ballot_key("c-1", 9, "m-1")[1]
        late = keys.ballot_key("c-1", 10, "m-1")[1]
        assert early < late

    def test_the_rounds_sort_before_the_members(self) -> None:
        first = keys.ballot_key("c-1", 1, "m-9")[1]
        second = keys.ballot_key("c-1", 2, "m-1")[1]
        assert first < second


class TestPrefixes:
    """A prefix selects one round, or every round."""

    def test_the_prefix_for_every_round_matches_a_ballot_key(self) -> None:
        prefix = keys.ballot_round_prefix()
        assert keys.ballot_key("c-1", 3, "m-1")[1].startswith(prefix)

    def test_the_prefix_for_one_round_matches_that_round(self) -> None:
        prefix = keys.ballot_round_prefix(2)
        assert keys.ballot_key("c-1", 2, "m-1")[1].startswith(prefix)

    def test_the_prefix_for_one_round_excludes_another_round(self) -> None:
        prefix = keys.ballot_round_prefix(2)
        assert not keys.ballot_key("c-1", 1, "m-1")[1].startswith(prefix)

    def test_the_meta_sort_key_is_not_a_prefix_of_a_ballot(self) -> None:
        assert not keys.ballot_key("c-1", 1, "m-1")[1].startswith(keys.META)

    def test_the_verdict_prefix_selects_verdicts_and_nothing_else(self) -> None:
        """A resumed cycle reads its verdicts back with this prefix."""
        prefix = keys.verdict_prefix()
        assert keys.verdict_key("cy-1", "zen-explicit")[1].startswith(prefix)
        assert not keys.plan_key("cy-1")[1].startswith(prefix)
        assert not keys.stage_key("cy-1", 0, "improve")[1].startswith(prefix)

    def test_the_summary_prefix_selects_summaries_and_nothing_else(self) -> None:
        """One issue partition holds a META record, questions, and summaries."""
        prefix = keys.summary_prefix()
        assert keys.summary_key("SOD-412", "2026-W52")[1].startswith(prefix)
        assert not keys.question_key("SOD-412", "q-1")[1].startswith(prefix)
        assert not keys.META.startswith(prefix)

    def test_the_summaries_sort_oldest_first(self) -> None:
        """An ISO week sorts as it reads, so a prefix query needs no sort of its own."""
        weeks = ["2026-W52", "2027-W01", "2026-W09", "2026-W10"]
        sorted_keys = sorted(keys.summary_key("SOD-412", week)[1] for week in weeks)
        assert sorted_keys == [
            "SUMMARY#2026-W09",
            "SUMMARY#2026-W10",
            "SUMMARY#2026-W52",
            "SUMMARY#2027-W01",
        ]

    def test_the_worker_prefix_selects_every_heartbeat(self) -> None:
        prefix = keys.worker_prefix()
        assert keys.worker_key("box-1")[1].startswith(prefix)
        assert keys.worker_key("box-2")[1].startswith(prefix)

    def test_the_worker_prefix_excludes_the_meta_sort_key(self) -> None:
        """Nothing writes a META record there today, and this says it cannot creep in."""
        assert not keys.META.startswith(keys.worker_prefix())

    def test_the_target_state_prefix_excludes_an_override(self) -> None:
        """``TARGET#`` and ``TARGETDEF#`` look alike, and the separator keeps them apart."""
        _, state_prefix = keys.target_state_key("sodbreak", "")
        assert not keys.target_override_key("sodbreak", "zen-a")[1].startswith(state_prefix)
        assert not keys.target_state_key("sodbreak", "zen-a")[1].startswith(
            keys.target_override_prefix()
        )

    def test_the_secret_prefix_excludes_a_score_request(self) -> None:
        assert not keys.score_request_key("sodbreak", "zen-a")[1].startswith(
            keys.project_secret_prefix()
        )
        assert not keys.project_secret_key("sodbreak", "X")[1].startswith(
            keys.score_request_prefix()
        )

    def test_the_project_partition_prefixes_select_their_own_kind(self) -> None:
        assert keys.project_secret_key("p", "X")[1].startswith(keys.project_secret_prefix())
        assert keys.target_override_key("p", "zen-a")[1].startswith(keys.target_override_prefix())
        assert not keys.PROJECT_CONFIG.startswith(keys.project_secret_prefix())
        assert not keys.PROJECT_CONFIG.startswith(keys.ticket_prefix())

    def test_the_user_partition_prefixes_select_their_own_kind(self) -> None:
        assert keys.session_key("u@x.io", "s")[1].startswith(keys.session_prefix())
        assert keys.api_token_key("u@x.io", "j")[1].startswith(keys.api_token_prefix())
        assert not keys.session_key("u@x.io", "s")[1].startswith(keys.api_token_prefix())
        assert not keys.META.startswith(keys.session_prefix())

    def test_the_rejection_prefix_selects_rejections_and_nothing_else(self) -> None:
        prefix = keys.rejection_prefix()
        assert keys.rejection_key("SOD-1", "cy-1")[1].startswith(prefix)
        assert not keys.question_key("SOD-1", "q-1")[1].startswith(prefix)
        assert not keys.summary_key("SOD-1", "2026-W52")[1].startswith(prefix)

    def test_the_rejections_sort_oldest_first(self) -> None:
        """A cycle id starts with its timestamp, so a prefix query reads them in order."""
        first = keys.rejection_key("SOD-1", "cy-20261201T120000-aaaaaa")[1]
        second = keys.rejection_key("SOD-1", "cy-20261230T120000-aaaaaa")[1]
        assert first < second


class TestBlobKeys:
    """A blob key groups by cycle, so one prefix lists a whole cycle's output."""

    def test_a_transcript_key_names_the_cycle_and_the_council(self) -> None:
        assert keys.transcript_blob_key("cy-1", "c-7") == "transcripts/cy-1/c-7.jsonl"

    def test_an_evidence_key_names_the_cycle_and_the_target(self) -> None:
        key = keys.evidence_blob_key("cy-1", "zen-explicit")
        assert key == "evidence/cy-1/zen-explicit.json"

    def test_a_diff_key_names_the_cycle_and_the_step(self) -> None:
        assert keys.diff_blob_key("cy-1", "step-3") == "diffs/cy-1/step-3.patch"

    def test_the_two_scorecards_of_one_cycle_get_two_keys(self) -> None:
        """Improve and Observe both score the project, so the stage name is in the key."""
        improve = keys.scorecard_blob_key("cy-1", "improve")
        observe = keys.scorecard_blob_key("cy-1", "observe")
        assert improve == "scorecards/cy-1/improve.json"
        assert improve != observe

    def test_a_plan_key_names_the_cycle(self) -> None:
        assert keys.plan_blob_key("cy-1") == "plans/cy-1/plan.json"

    @pytest.mark.parametrize(
        "key",
        [
            keys.transcript_blob_key("cy-1", "c-7"),
            keys.evidence_blob_key("cy-1", "zen-explicit"),
            keys.diff_blob_key("cy-1", "step-3"),
            keys.scorecard_blob_key("cy-1", "improve"),
            keys.plan_blob_key("cy-1"),
        ],
    )
    def test_no_blob_key_starts_with_a_separator(self, key: str) -> None:
        assert not key.startswith("/")

    def test_one_prefix_selects_every_transcript_of_one_cycle(self) -> None:
        same = keys.transcript_blob_key("cy-1", "c-8")
        other = keys.transcript_blob_key("cy-2", "c-9")
        assert same.startswith("transcripts/cy-1/")
        assert not other.startswith("transcripts/cy-1/")

    def test_a_standalone_council_still_gets_a_transcript_key(self) -> None:
        key = keys.transcript_blob_key("standalone", "c-7")
        assert key == "transcripts/standalone/c-7.jsonl"
