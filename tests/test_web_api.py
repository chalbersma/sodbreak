"""Cover the JSON API.

Every test here runs against the seeded example in ``tests/test_web_reader.py``, so an
endpoint test and a page test cannot describe two different stores.

The tests read through the Flask test client rather than calling a handler. That is what
exercises the parts the handler does not own. The query argument schema, the response
schema, the status code, and the registered URL all sit outside the function body.

:func:`web_settings` and :func:`make_app` live here because ``tests/test_web_views.py``
imports them. One application builder keeps the two halves on one configuration.
"""

from __future__ import annotations

import datetime as dt
from typing import TYPE_CHECKING, Any

import pytest
from flask import Flask
from flask_smorest import Api

from sodbreak.config import Settings
from sodbreak.loop.engine import project_record
from sodbreak.models.work import FrameworkTicket, TicketState, WorkItemStatus
from sodbreak.storage.memory import MemoryBlobStore, MemoryRecordStore
from sodbreak.web.api import API_NAME_PREFIX, BLUEPRINT_MODULES, register_api
from sodbreak.web.app import create_app
from sodbreak.web.context import EXTENSION_KEY
from sodbreak.web.writer import MAX_TOKEN_MULTIPLIER
from test_web_reader import (
    ANSWERED_QUESTION_ID,
    COUNCIL_ID,
    CYCLE_ID,
    ISSUE_KEY,
    OLD_CYCLE_ID,
    OPEN_QUESTION_ID,
    PROJECT_ID,
    STANDALONE_COUNCIL_ID,
    TARGET_IDS,
    make_cycle,
    make_registry,
    make_state,
    make_work_item,
    put_cycle,
    put_work,
    seed,
)

if TYPE_CHECKING:
    from flask.testing import FlaskClient

    from sodbreak.targets.registry import TargetRegistry

#: The prefix every endpoint sits under. The settings own it, and the tests read it once.
PREFIX = "/api/v1"

#: The dev user every web test runs as. Every write records it as the actor.
DEV_USER = "dev@example.invalid"

#: Every project endpoint sits under this prefix.
PP = f"{PREFIX}/projects/{PROJECT_ID}"

#: The same prefix as the OpenAPI document spells it, with the converter left in.
DOC_PP = f"{PREFIX}/projects/{{project_id}}"


def web_settings(**overrides: Any) -> Settings:
    """Build settings for a web test.

    The secret key is set, so no test logs the generated key warning. The storage backend
    is ``memory``, although every test passes its stores in, because a settings value that
    contradicts the wiring would mislead a later reader.

    :param overrides: Values that replace the defaults.
    :returns: The settings.
    """
    values: dict[str, Any] = {
        "project": {"id": PROJECT_ID, "maturity": 2, "pass_level": 4},
        "storage": {"backend": "memory"},
        "web": {"api_prefix": PREFIX},
        "web_secret_key": "a key for the tests",
        # The dev user signs every request in as a platform admin, so a page test and an
        # endpoint test need no login. ``tests/test_web_security.py`` builds its own
        # application with no dev user and walks the gate.
        "auth": {"dev_user": DEV_USER},
    }
    values.update(overrides)
    return Settings(**values)


def make_app(
    records: MemoryRecordStore,
    blobs: MemoryBlobStore,
    registry: TargetRegistry,
    **overrides: Any,
) -> Flask:
    """Build one application over the given stores.

    :param records: The record store.
    :param blobs: The blob store.
    :param registry: The target library.
    :param overrides: Settings values that replace the defaults.
    :returns: The application, in testing mode.
    """
    app = create_app(
        web_settings(**overrides),
        records=records,
        blobs=blobs,
        registry=registry,
    )
    app.config.update(TESTING=True, WTF_CSRF_ENABLED=False)
    return app


@pytest.fixture
def records() -> MemoryRecordStore:
    """Return a record store holding the seeded example.

    :returns: The store.
    """
    return MemoryRecordStore()


@pytest.fixture
def blobs() -> MemoryBlobStore:
    """Return a blob store holding the seeded transcripts.

    :returns: The store.
    """
    return MemoryBlobStore()


@pytest.fixture
def registry() -> TargetRegistry:
    """Return the target library the web tests read.

    :returns: The registry.
    """
    return make_registry()


@pytest.fixture
def app(
    records: MemoryRecordStore,
    blobs: MemoryBlobStore,
    registry: TargetRegistry,
    no_config_file: Any,
) -> Flask:
    """Return an application over the seeded stores.

    :param records: The record store.
    :param blobs: The blob store.
    :param registry: The target library.
    :param no_config_file: Keeps a developer's own config file out of the test.
    :returns: The application.
    """
    seed(records, blobs)
    return make_app(records, blobs, registry)


@pytest.fixture
def client(app: Flask) -> FlaskClient:
    """Return a test client over the seeded application.

    :param app: The application.
    :returns: The client.
    """
    return app.test_client()


@pytest.fixture
def bare(
    records: MemoryRecordStore,
    blobs: MemoryBlobStore,
    registry: TargetRegistry,
    no_config_file: Any,
) -> FlaskClient:
    """Return a client over two empty stores.

    :param records: The record store.
    :param blobs: The blob store.
    :param registry: The target library.
    :param no_config_file: Keeps a developer's own config file out of the test.
    :returns: The client.
    """
    return make_app(records, blobs, registry).test_client()


def groom_of(app: Flask) -> Any:
    """Build the framework issue channel of the seeded project, the way a request does.

    :param app: The application.
    :returns: The channel.
    """
    from sodbreak.jira.groom import GroomChannel

    ctx = app.extensions[EXTENSION_KEY]
    return GroomChannel.from_settings(ctx.settings, records=ctx.records, targets=ctx.registry)


def writer_of(app: Flask) -> Any:
    """Build the writer of the seeded project, the way a request does.

    :param app: The application.
    :returns: The writer.
    """
    from sodbreak.web.writer import StoreWriter

    ctx = app.extensions[EXTENSION_KEY]
    return StoreWriter(records=ctx.records, project_id=ctx.settings.project.id, groom=groom_of(app))


def feedback_of(app: Flask) -> Any:
    """Build the question channel of the seeded project, the way a request does.

    :param app: The application.
    :returns: The channel.
    """
    from sodbreak.jira.feedback import FeedbackChannel

    ctx = app.extensions[EXTENSION_KEY]
    return FeedbackChannel.from_settings(ctx.settings, records=ctx.records)


def _url(path: str) -> str:
    """Place one path under the project, unless it names a platform route.

    :param path: The path, such as ``/cycles`` or ``/health``.
    :returns: The full URL.
    """
    platform = ("/health", "/status", "/openapi", "/projects", "/queue")
    return f"{PREFIX}{path}" if path.startswith(platform) else f"{PP}{path}"


def get(client: FlaskClient, path: str, **query: Any) -> Any:
    """Read one endpoint and return the decoded body.

    :param client: The test client.
    :param path: The path under the API prefix.
    :param query: The query arguments.
    :returns: The decoded JSON body.
    """
    response = client.get(_url(path), query_string=query)
    assert response.status_code == 200, response.get_json()
    return response.get_json()


def status(client: FlaskClient, path: str, **query: Any) -> int:
    """Read one endpoint and return only the status code.

    :param client: The test client.
    :param path: The path under the API prefix.
    :param query: The query arguments.
    :returns: The status code.
    """
    return client.get(_url(path), query_string=query).status_code


class TestHealth:
    def test_both_stores_answer(self, client: FlaskClient) -> None:
        """A readiness probe reads the status and a person reads the rest."""
        body = get(client, "/health")
        assert body["status"] == "ok"
        assert body["records"]["backend"] == "memory"
        assert body["blobs"]["backend"] == "memory"

    def test_the_endpoint_answers_before_anything_is_recorded(self, bare: FlaskClient) -> None:
        """An empty store is healthy. It is empty, not broken."""
        assert get(bare, "/health")["status"] == "ok"


class TestProject:
    def test_the_project_reads_with_its_proposal(self, client: FlaskClient) -> None:
        """A waiting promotion is what the dashboard asks a person to confirm."""
        body = get(client, "/project")
        assert body["maturity"] == 2
        assert body["proposal"]["move"] == "promote"
        assert body["proposal"]["applied"] is False

    def test_a_fresh_project_reads_as_maturity_one(self, bare: FlaskClient) -> None:
        """A new install answers with the truth rather than a 404."""
        body = get(bare, "/project")
        assert body["maturity"] == 1
        assert body["proposal"] is None

    def test_a_running_queue_reads_as_not_paused(self, client: FlaskClient) -> None:
        """This field is the switch a worker reads between polls, so it is never absent."""
        assert get(client, "/project")["queue_paused"] is False

    def test_a_fresh_project_reads_as_not_paused(self, bare: FlaskClient) -> None:
        """A store with no project record must not read as a held queue."""
        assert get(bare, "/project")["queue_paused"] is False

    def test_a_paused_queue_reads_as_paused(
        self,
        client: FlaskClient,
        records: MemoryRecordStore,
    ) -> None:
        """Anything outside the loop asks this route whether work is held."""
        records.put(project_record(make_state(paused=True)))
        body = get(client, "/project")
        assert body["queue_paused"] is True
        assert body["paused_by"] == "web"

    def test_the_bands_cover_every_maturity_the_library_uses(self, client: FlaskClient) -> None:
        """One band per maturity value, lowest first. One average would hide a promotion."""
        bands = get(client, "/project/bands")
        assert [band["maturity"] for band in bands] == [1, 2, 5]
        assert [band["active"] for band in bands] == [True, True, False]

    def test_a_band_counts_only_the_scored_targets(self, client: FlaskClient) -> None:
        """The third target carries no verdict, so its band scores nothing."""
        bands = {band["maturity"]: band for band in get(client, "/project/bands")}
        assert bands[1]["scored"] == 1
        assert bands[1]["passing"] == 1
        assert bands[5]["scored"] == 0
        assert bands[5]["mean_score"] == 0.0


class TestCycleList:
    def test_the_listing_holds_both_cycles(self, client: FlaskClient) -> None:
        """Two cycles ran, and both are recorded."""
        found = get(client, "/cycles")
        assert {cycle["id"] for cycle in found} == {OLD_CYCLE_ID, CYCLE_ID}

    def test_a_listed_cycle_carries_no_stage_record(self, client: FlaskClient) -> None:
        """Four stage records per row would cost one query per row."""
        assert all("stages" not in cycle for cycle in get(client, "/cycles"))

    def test_a_status_filter_narrows_the_listing(self, client: FlaskClient) -> None:
        """The dashboard reads one status at a time."""
        assert [cycle["id"] for cycle in get(client, "/cycles", status="failed")] == [OLD_CYCLE_ID]

    def test_a_limit_truncates_the_listing(self, client: FlaskClient) -> None:
        """A page shows a handful of rows."""
        assert len(get(client, "/cycles", limit=1)) == 1

    @pytest.mark.parametrize("query", [{"status": "nonsense"}, {"limit": 0}, {"limit": 201}])
    def test_a_bad_query_argument_fails_the_request(
        self,
        client: FlaskClient,
        query: dict[str, Any],
    ) -> None:
        """A query string must not be able to choose the cost of a query."""
        assert status(client, "/cycles", **query) == 422


class TestCycleDetail:
    def test_one_cycle_reads_with_its_stage_records(self, client: FlaskClient) -> None:
        """A cycle detail page shows what each of the four stages did."""
        body = get(client, f"/cycles/{CYCLE_ID}")
        assert [stage["stage"] for stage in body["stages"]] == [
            "improve",
            "plan",
            "act",
            "observe",
        ]

    def test_an_unknown_cycle_is_a_404(self, client: FlaskClient) -> None:
        """The message names the id, so a caller can see a typo."""
        response = client.get(f"{PP}/cycles/nope")
        assert response.status_code == 404
        assert "nope" in response.get_json()["message"]


class TestCycleScoring:
    def test_the_improve_scorecard_holds_every_verdict(self, client: FlaskClient) -> None:
        """Improve scores every active target, and the cycle recorded two."""
        body = get(client, f"/cycles/{CYCLE_ID}/scorecard")
        assert {score["target_id"] for score in body["scores"]} == {
            TARGET_IDS[0],
            TARGET_IDS[1],
        }

    def test_the_observe_scorecard_reads_its_own_records(self, client: FlaskClient) -> None:
        """Observe scores under its own cycle id, so it overwrites no Improve record."""
        body = get(client, f"/cycles/{CYCLE_ID}/scorecard", stage="observe")
        assert [score["level"] for score in body["scores"]] == [5]

    def test_the_two_stages_disagree_on_purpose(self, client: FlaskClient) -> None:
        """The loop compares the two scorecards to decide a maturity move."""
        improve = get(client, f"/cycles/{CYCLE_ID}/verdicts")
        observe = get(client, f"/cycles/{CYCLE_ID}/verdicts", stage="observe")
        assert len(improve) == 2
        assert len(observe) == 1
        assert observe[0]["level"] > improve[0]["level"]

    @pytest.mark.parametrize("stage", ["plan", "act", "nonsense"])
    def test_a_stage_that_scores_nothing_fails_the_request(
        self,
        client: FlaskClient,
        stage: str,
    ) -> None:
        """Only two of the four stages score, so the other two are a caller mistake."""
        assert status(client, f"/cycles/{CYCLE_ID}/scorecard", stage=stage) == 422

    def test_a_cycle_with_no_verdict_is_a_404_on_the_scorecard(
        self,
        client: FlaskClient,
    ) -> None:
        """The failed cycle never reached a council."""
        assert status(client, f"/cycles/{OLD_CYCLE_ID}/scorecard") == 404

    def test_a_cycle_with_no_verdict_reads_as_an_empty_verdict_list(
        self,
        client: FlaskClient,
    ) -> None:
        """A list of nothing is a 200. Nothing was asked for that does not exist."""
        assert get(client, f"/cycles/{OLD_CYCLE_ID}/verdicts") == []

    def test_an_unknown_cycle_is_a_404_on_the_scorecard(self, client: FlaskClient) -> None:
        """The cycle read happens first, so the 404 names the cycle."""
        assert status(client, "/cycles/nope/scorecard") == 404


class TestCyclePlan:
    def test_the_plan_reads_with_its_steps_in_order(self, client: FlaskClient) -> None:
        """A step depends on the step before it, so the order carries meaning."""
        body = get(client, f"/cycles/{CYCLE_ID}/plan")
        assert [step["id"] for step in body["steps"]] == ["step-1", "step-2"]
        assert body["steps"][1]["depends_on"] == ["step-1"]

    def test_a_step_names_the_targets_it_advances(self, client: FlaskClient) -> None:
        """That is what joins a commit to the verdict that motivated it."""
        body = get(client, f"/cycles/{CYCLE_ID}/plan")
        assert body["steps"][1]["targets"] == [TARGET_IDS[0], TARGET_IDS[1]]

    def test_a_cycle_with_no_plan_is_a_404(self, client: FlaskClient) -> None:
        """The failed cycle never reached the Plan stage."""
        assert status(client, f"/cycles/{OLD_CYCLE_ID}/plan") == 404


class TestTargets:
    def test_the_listing_holds_every_loaded_target(self, client: FlaskClient) -> None:
        """The library loads at startup, so this read touches no store."""
        assert [target["id"] for target in get(client, "/targets")] == sorted(TARGET_IDS)

    def test_a_listed_target_carries_no_body(self, client: FlaskClient) -> None:
        """A markdown body runs to pages, and a list page shows one line."""
        assert all("body" not in target for target in get(client, "/targets"))

    def test_a_maturity_filter_returns_the_active_targets(self, client: FlaskClient) -> None:
        """A target is active when its maturity is at or below the project maturity."""
        found = get(client, "/targets", maturity=2)
        assert {target["id"] for target in found} == {TARGET_IDS[0], TARGET_IDS[1]}

    def test_a_tag_filter_narrows_the_listing(self, client: FlaskClient) -> None:
        """One target carries the security tag."""
        assert [target["id"] for target in get(client, "/targets", tag="security")] == [
            TARGET_IDS[0]
        ]

    def test_the_two_filters_combine(self, client: FlaskClient) -> None:
        """The operations target sits at maturity 5, so maturity 2 excludes it."""
        assert get(client, "/targets", maturity=2, tag="operations") == []

    def test_an_unknown_tag_returns_an_empty_listing(self, client: FlaskClient) -> None:
        """An unknown tag is not an error. No target carries it."""
        assert get(client, "/targets", tag="nonsense") == []

    @pytest.mark.parametrize("maturity", [0, 11, "nonsense"])
    def test_a_maturity_outside_the_range_fails_the_request(
        self,
        client: FlaskClient,
        maturity: Any,
    ) -> None:
        """Maturity runs from 1 to 10, and the schema says so."""
        assert status(client, "/targets", maturity=maturity) == 422

    def test_one_target_reads_with_its_rubric_and_its_body(self, client: FlaskClient) -> None:
        """The rubric is what turns a ballot into a level rather than a number."""
        body = get(client, f"/targets/{TARGET_IDS[0]}")
        assert body["body"].startswith("## Intent")
        assert sorted(body["rubric"]) == ["1", "2", "3", "4", "5"]

    def test_an_unknown_target_is_a_404(self, client: FlaskClient) -> None:
        """The message says loaded rather than recorded, because a target is a file."""
        response = client.get(f"{PP}/targets/nope")
        assert response.status_code == 404
        assert "loaded" in response.get_json()["message"]


class TestTargetVerdict:
    def test_the_latest_verdict_reads_from_the_target_state(self, client: FlaskClient) -> None:
        """One read rather than a walk over every cycle."""
        body = get(client, f"/targets/{TARGET_IDS[0]}/verdict")
        assert body["level"] == 4
        assert body["status"] == "pass"

    def test_a_cached_verdict_says_so(self, client: FlaskClient) -> None:
        """A cached verdict rests on no fresh judgment, so it cannot build a streak."""
        assert get(client, f"/targets/{TARGET_IDS[1]}/verdict")["cached"] is True

    def test_an_unscored_target_is_a_404(self, client: FlaskClient) -> None:
        """The third target sits above the project maturity, so nothing scored it."""
        assert status(client, f"/targets/{TARGET_IDS[2]}/verdict") == 404


class TestCouncils:
    def test_one_run_reads_with_its_shape_and_its_cost(self, client: FlaskClient) -> None:
        """The shape is the experiment, so the shape is recorded beside the result."""
        body = get(client, f"/councils/{COUNCIL_ID}")
        assert body["members"] == 3
        assert body["rounds"] == 2
        assert body["control_member_id"] == "m-3"
        assert body["usage"]["usd"] == pytest.approx(0.06)

    def test_an_unknown_council_is_a_404(self, client: FlaskClient) -> None:
        """The id is built from the cycle and the target, so a typo is likely."""
        assert status(client, "/councils/nope") == 404

    def test_every_ballot_reads_back(self, client: FlaskClient) -> None:
        """Three round one ballots and two revisions."""
        found = get(client, f"/councils/{COUNCIL_ID}/ballots")
        assert [ballot["round"] for ballot in found] == [1, 1, 1, 2, 2]

    def test_round_one_is_the_honest_disagreement_signal(self, client: FlaskClient) -> None:
        """No member has seen another ballot yet, so the spread is real."""
        found = get(client, f"/councils/{COUNCIL_ID}/ballots/1")
        assert sorted(ballot["level"] for ballot in found) == [2, 4, 5]

    def test_the_later_round_shows_what_the_discussion_moved(self, client: FlaskClient) -> None:
        """A revision names the round it revised."""
        found = get(client, f"/councils/{COUNCIL_ID}/ballots/2")
        assert [ballot["level"] for ballot in found] == [4, 4]
        assert all(ballot["revised_from"] == 1 for ballot in found)

    def test_the_control_member_skips_the_discussion(self, client: FlaskClient) -> None:
        """Its final ballot shows what the discussion was worth. It costs no extra call."""
        found = get(client, f"/councils/{COUNCIL_ID}/ballots")
        control = [ballot for ballot in found if ballot["is_control"]]
        assert [ballot["round"] for ballot in control] == [1]

    def test_a_round_number_starts_at_one(self, client: FlaskClient) -> None:
        """Round zero is a caller mistake, not an empty result."""
        assert status(client, f"/councils/{COUNCIL_ID}/ballots/0") == 422

    def test_an_absent_round_reads_as_an_empty_listing(self, client: FlaskClient) -> None:
        """The council ran two rounds, so round three holds nothing."""
        assert get(client, f"/councils/{COUNCIL_ID}/ballots/3") == []

    def test_the_transcript_holds_one_event_of_every_kind(self, client: FlaskClient) -> None:
        """A reviewer reads the discussion, not only the verdict."""
        found = get(client, f"/councils/{COUNCIL_ID}/transcript")
        assert [event["type"] for event in found] == [
            "brief",
            "ballot",
            "discussion",
            "revision",
            "nomination",
            "election",
            "verdict",
            "dissent",
        ]

    def test_a_standalone_council_keeps_its_own_transcript(self, client: FlaskClient) -> None:
        """A standalone run belongs to no cycle, and the key reflects that."""
        found = get(client, f"/councils/{STANDALONE_COUNCIL_ID}/transcript")
        assert len(found) == 2

    def test_a_council_with_no_transcript_reads_as_empty(
        self,
        client: FlaskClient,
        blobs: MemoryBlobStore,
    ) -> None:
        """A council that is still running has written nothing yet, which is not an error."""
        for key in list(blobs.list_keys("transcripts/")):
            blobs.delete(key)
        assert get(client, f"/councils/{COUNCIL_ID}/transcript") == []


class TestWork:
    def test_the_queue_holds_the_seeded_issue(self, client: FlaskClient) -> None:
        """Jira supplies the work and the record store holds the claim."""
        assert [item["key"] for item in get(client, "/work")] == [ISSUE_KEY]

    def test_an_item_carries_its_lease(self, client: FlaskClient) -> None:
        """The lease is what stops two workers running one issue."""
        assert get(client, "/work")[0]["lease"]["owner"] == "worker-1"

    def test_a_status_filter_narrows_the_queue(self, client: FlaskClient) -> None:
        """The seeded item is running, so the queued listing is empty."""
        assert get(client, "/work", status="running") != []
        assert get(client, "/work", status="queued") == []

    def test_one_item_reads_back(self, client: FlaskClient) -> None:
        """The detail page shows the branch and the workspace."""
        body = get(client, f"/work/{ISSUE_KEY}")
        assert body["branch"] == f"sodbreak/{ISSUE_KEY.lower()}"
        assert body["cycle_ids"] == [OLD_CYCLE_ID, CYCLE_ID]

    def test_an_unknown_issue_is_a_404(self, client: FlaskClient) -> None:
        """Jira holds the issue. This store holds only what the loop claimed."""
        assert status(client, "/work/SOD-999") == 404

    def test_the_questions_of_one_issue_read_back(self, client: FlaskClient) -> None:
        """Both questions sit in the same work partition."""
        found = get(client, f"/work/{ISSUE_KEY}/questions")
        assert {question["id"] for question in found} == {
            OPEN_QUESTION_ID,
            ANSWERED_QUESTION_ID,
        }


class TestTheTargetTicket:
    """Cover the draft read and the request write.

    The channel this process holds carries no queue, so nothing here reaches a Jira board.
    :mod:`tests.test_jira_groom` covers the filing itself.
    """

    #: The target the seeded store scores below the pass level.
    FAILING = TARGET_IDS[1]

    def test_a_failing_target_returns_the_draft(self, client: FlaskClient) -> None:
        """An API client reads what the page shows, from the same composed draft."""
        body = get(client, f"/targets/{self.FAILING}/ticket")
        assert body["fails"] is True
        assert body["draft"]["labels"] == [f"sbstandard:{self.FAILING}"]
        assert body["draft"]["target_id"] == self.FAILING
        assert body["ticket"] is None

    def test_a_passing_target_returns_no_draft(self, client: FlaskClient) -> None:
        """A target that needs no issue is an answer rather than an error."""
        body = get(client, f"/targets/{TARGET_IDS[0]}/ticket")
        assert body["fails"] is False
        assert body["draft"] is None

    def test_an_unscored_target_returns_no_draft(self, client: FlaskClient) -> None:
        """No verdict counts as passing, so this must not read as a failing target."""
        body = get(client, f"/targets/{TARGET_IDS[2]}/ticket")
        assert body["fails"] is False
        assert body["draft"] is None
        assert body["ticket"] is None

    def test_an_unknown_target_is_a_404(self, client: FlaskClient) -> None:
        """The message says loaded rather than recorded, because a target is a file."""
        response = client.get(f"{PP}/targets/nope/ticket")
        assert response.status_code == 404
        assert "loaded" in response.get_json()["message"]

    def test_the_post_records_a_request(self, app: Flask, client: FlaskClient) -> None:
        """The route writes a record. The worker reaches the Jira board, and nothing else does."""
        response = client.post(f"{PP}/targets/{self.FAILING}/ticket")
        assert response.status_code == 200, response.get_json()
        assert response.get_json()["state"] == "requested"
        assert response.get_json()["requested_by"] == DEV_USER
        held = groom_of(app).get(self.FAILING)
        assert held is not None
        assert held.state is TicketState.REQUESTED

    def test_the_ticket_then_reads_back(self, client: FlaskClient) -> None:
        """A client that wrote the request needs to read the state it produced."""
        client.post(f"{PP}/targets/{self.FAILING}/ticket")
        assert get(client, f"/targets/{self.FAILING}/ticket")["ticket"]["state"] == "requested"

    def test_a_repeat_post_is_safe(self, app: Flask, client: FlaskClient) -> None:
        """A client that retries on a timeout must not get two issues."""
        client.post(f"{PP}/targets/{self.FAILING}/ticket")
        assert client.post(f"{PP}/targets/{self.FAILING}/ticket").status_code == 200
        assert len(groom_of(app).tickets()) == 1

    def test_an_unknown_target_refuses_the_post(self, client: FlaskClient) -> None:
        """A 404 names the cause. A 409 would say the request was understood."""
        assert client.post(f"{PP}/targets/nope/ticket").status_code == 404

    def test_a_passing_target_refuses_the_post(self, client: FlaskClient) -> None:
        """The request names a real target and asks for a change the target does not need."""
        response = client.post(f"{PP}/targets/{TARGET_IDS[0]}/ticket")
        assert response.status_code == 409
        assert "does not fail right now" in response.get_json()["message"]

    def test_an_open_issue_refuses_the_post(self, app: Flask, client: FlaskClient) -> None:
        """A second issue for one target is a duplicate rather than a decision."""
        groom_of(app).save(
            FrameworkTicket(
                project_id=PROJECT_ID,
                target_id=self.FAILING,
                state=TicketState.FILED,
                issue_key="ABC-401",
            )
        )
        response = client.post(f"{PP}/targets/{self.FAILING}/ticket")
        assert response.status_code == 409
        assert "ABC-401 is already open" in response.get_json()["message"]


class TestWorkRequeue:
    """Cover the one write in the API.

    A failed item is unclaimable, so the worker skips it forever. This endpoint moves the
    status back to queued and drops the lease. It starts no cycle. The worker claims the
    item on its next poll and runs a new one.
    """

    @staticmethod
    def fail(records: MemoryRecordStore) -> None:
        """Make the seeded issue read failed, with no lease.

        :param records: The record store.
        """
        put_work(records, make_work_item(status=WorkItemStatus.FAILED, leased=False))

    def test_a_failed_item_returns_to_the_queue(
        self,
        client: FlaskClient,
        records: MemoryRecordStore,
    ) -> None:
        """This is the whole endpoint. Everything else is a refusal."""
        self.fail(records)
        response = client.post(f"{PP}/work/{ISSUE_KEY}/requeue")
        assert response.status_code == 200, response.get_json()
        assert response.get_json()["status"] == "queued"

    def test_the_listing_then_shows_it_as_queued(
        self,
        client: FlaskClient,
        records: MemoryRecordStore,
    ) -> None:
        """The status index reads the record field, so a bad write hides the item."""
        self.fail(records)
        client.post(f"{PP}/work/{ISSUE_KEY}/requeue")
        assert [item["key"] for item in get(client, "/work", status="queued")] == [ISSUE_KEY]

    def test_the_response_drops_the_lease(
        self,
        client: FlaskClient,
        records: MemoryRecordStore,
    ) -> None:
        """A lease blocks a claim, and a cycle that raised can leave one behind."""
        put_work(records, make_work_item(status=WorkItemStatus.FAILED, leased=True))
        response = client.post(f"{PP}/work/{ISSUE_KEY}/requeue")
        assert response.get_json()["lease"] is None

    def test_an_unknown_issue_is_a_404(self, client: FlaskClient) -> None:
        """The request names an item that does not exist, so nothing can act on it."""
        assert client.post(f"{PP}/work/SOD-999/requeue").status_code == 404

    def test_an_item_that_is_not_failed_is_a_409(self, client: FlaskClient) -> None:
        """The seeded item is running. It names a real item and asks for an illegal change."""
        response = client.post(f"{PP}/work/{ISSUE_KEY}/requeue")
        assert response.status_code == 409
        assert "requeue needs failed" in response.get_json()["message"]

    def test_a_get_is_not_allowed(self, client: FlaskClient) -> None:
        """A write behind a GET would run from a link, and this one spends money."""
        assert status(client, f"/work/{ISSUE_KEY}/requeue") == 405

    def test_the_endpoint_appears_in_the_document(self, client: FlaskClient) -> None:
        """A write nobody documents is a write nobody audits."""
        paths = get(client, "/openapi.json")["paths"]
        assert "post" in paths[f"{DOC_PP}/work/{{issue_key}}/requeue"]

    def test_the_document_says_what_a_call_needs(self, client: FlaskClient) -> None:
        """A client reads the document first, so it has to name the token and the roles."""
        description = get(client, "/openapi.json")["info"]["description"]
        assert "Bearer" in description
        assert "watcher" in description
        assert "actor" in description
        assert "/health" in description


class TestTheRequeueTokenMultiplier:
    """The body may raise the token ceiling for the next cycle alone."""

    @staticmethod
    def fail(records: MemoryRecordStore) -> None:
        """Make the seeded issue read failed, with no lease.

        :param records: The record store.
        """
        put_work(records, make_work_item(status=WorkItemStatus.FAILED, leased=False))

    def test_an_absent_body_still_works(
        self,
        client: FlaskClient,
        records: MemoryRecordStore,
    ) -> None:
        """The field is an addition, so every caller that predates it keeps working."""
        self.fail(records)
        response = client.post(f"{PP}/work/{ISSUE_KEY}/requeue")
        assert response.status_code == 200, response.get_json()
        assert response.get_json()["token_multiplier"] is None

    def test_an_empty_body_still_works(
        self,
        client: FlaskClient,
        records: MemoryRecordStore,
    ) -> None:
        self.fail(records)
        response = client.post(f"{PP}/work/{ISSUE_KEY}/requeue", json={})
        assert response.status_code == 200, response.get_json()
        assert response.get_json()["token_multiplier"] is None

    def test_a_multiplier_lands_on_the_item(
        self,
        client: FlaskClient,
        records: MemoryRecordStore,
    ) -> None:
        self.fail(records)
        response = client.post(
            f"{PP}/work/{ISSUE_KEY}/requeue",
            json={"token_multiplier": 2.0},
        )
        assert response.status_code == 200, response.get_json()
        assert response.get_json()["token_multiplier"] == 2.0

    def test_one_times_the_ceiling_reads_back_as_absent(
        self,
        client: FlaskClient,
        records: MemoryRecordStore,
    ) -> None:
        """One representation keeps the engine from carrying two cases."""
        self.fail(records)
        response = client.post(
            f"{PP}/work/{ISSUE_KEY}/requeue",
            json={"token_multiplier": 1.0},
        )
        assert response.get_json()["token_multiplier"] is None

    def test_a_multiplier_above_the_ceiling_is_a_422(
        self,
        client: FlaskClient,
        records: MemoryRecordStore,
    ) -> None:
        """The schema range catches it before the writer does, so the error names the field."""
        self.fail(records)
        response = client.post(
            f"{PP}/work/{ISSUE_KEY}/requeue",
            json={"token_multiplier": MAX_TOKEN_MULTIPLIER + 1},
        )
        assert response.status_code == 422

    def test_a_multiplier_below_one_is_a_422(
        self,
        client: FlaskClient,
        records: MemoryRecordStore,
    ) -> None:
        """Lowering the ceiling is not what this field is for."""
        self.fail(records)
        response = client.post(
            f"{PP}/work/{ISSUE_KEY}/requeue",
            json={"token_multiplier": 0.5},
        )
        assert response.status_code == 422

    def test_a_refused_body_leaves_the_item_failed(
        self,
        client: FlaskClient,
        records: MemoryRecordStore,
    ) -> None:
        """A 422 must not queue the item under the old ceiling."""
        self.fail(records)
        client.post(f"{PP}/work/{ISSUE_KEY}/requeue", json={"token_multiplier": 99})
        assert get(client, f"/work/{ISSUE_KEY}")["status"] == "failed"

    def test_the_field_appears_in_the_document(self, client: FlaskClient) -> None:
        """A caller reads the ceiling from the document rather than from a 422."""
        schemas = get(client, "/openapi.json")["components"]["schemas"]
        field = schemas["RequeueArgs"]["properties"]["token_multiplier"]
        assert field["maximum"] == MAX_TOKEN_MULTIPLIER

    def test_an_absent_body_asks_for_no_refresh(
        self,
        client: FlaskClient,
        records: MemoryRecordStore,
    ) -> None:
        """The refresh discards work, so no caller gets it by accident."""
        self.fail(records)
        response = client.post(f"{PP}/work/{ISSUE_KEY}/requeue")
        assert response.get_json()["refresh_from_origin"] is False

    def test_the_refresh_lands_on_the_item(
        self,
        client: FlaskClient,
        records: MemoryRecordStore,
    ) -> None:
        self.fail(records)
        response = client.post(
            f"{PP}/work/{ISSUE_KEY}/requeue",
            json={"refresh_from_origin": True},
        )
        assert response.status_code == 200, response.get_json()
        assert response.get_json()["refresh_from_origin"] is True

    def test_the_refresh_survives_a_read(
        self,
        client: FlaskClient,
        records: MemoryRecordStore,
    ) -> None:
        """The worker reads the stored item, so the write has to reach the record."""
        self.fail(records)
        client.post(f"{PP}/work/{ISSUE_KEY}/requeue", json={"refresh_from_origin": True})
        assert get(client, f"/work/{ISSUE_KEY}")["refresh_from_origin"] is True

    def test_both_options_travel_together(
        self,
        client: FlaskClient,
        records: MemoryRecordStore,
    ) -> None:
        self.fail(records)
        response = client.post(
            f"{PP}/work/{ISSUE_KEY}/requeue",
            json={"token_multiplier": 2.0, "refresh_from_origin": True},
        )
        body = response.get_json()
        assert body["token_multiplier"] == 2.0
        assert body["refresh_from_origin"] is True

    def test_the_refresh_appears_in_the_document(self, client: FlaskClient) -> None:
        """A caller finds the option by reading the document, not by guessing a name."""
        schemas = get(client, "/openapi.json")["components"]["schemas"]
        assert "refresh_from_origin" in schemas["RequeueArgs"]["properties"]

    def test_an_absent_body_asks_for_no_discard(
        self,
        client: FlaskClient,
        records: MemoryRecordStore,
    ) -> None:
        """The discard throws every commit away, so no caller gets it by accident."""
        self.fail(records)
        response = client.post(f"{PP}/work/{ISSUE_KEY}/requeue")
        assert response.get_json()["discard_commits"] is False

    def test_the_discard_lands_on_the_item(
        self,
        client: FlaskClient,
        records: MemoryRecordStore,
    ) -> None:
        self.fail(records)
        response = client.post(
            f"{PP}/work/{ISSUE_KEY}/requeue",
            json={"discard_commits": True},
        )
        assert response.status_code == 200, response.get_json()
        assert response.get_json()["discard_commits"] is True

    def test_the_discard_survives_a_read(
        self,
        client: FlaskClient,
        records: MemoryRecordStore,
    ) -> None:
        self.fail(records)
        client.post(f"{PP}/work/{ISSUE_KEY}/requeue", json={"discard_commits": True})
        assert get(client, f"/work/{ISSUE_KEY}")["discard_commits"] is True

    def test_both_resets_together_answer_422(
        self,
        client: FlaskClient,
        records: MemoryRecordStore,
    ) -> None:
        """They ask for opposite moves. A 422 names the field, and a 409 would not."""
        self.fail(records)
        response = client.post(
            f"{PP}/work/{ISSUE_KEY}/requeue",
            json={"refresh_from_origin": True, "discard_commits": True},
        )
        assert response.status_code == 422
        assert "Pick one" in str(response.get_json())

    def test_a_refused_pair_writes_nothing(
        self,
        client: FlaskClient,
        records: MemoryRecordStore,
    ) -> None:
        self.fail(records)
        client.post(
            f"{PP}/work/{ISSUE_KEY}/requeue",
            json={"refresh_from_origin": True, "discard_commits": True},
        )
        assert get(client, f"/work/{ISSUE_KEY}")["status"] == WorkItemStatus.FAILED.value

    def test_the_discard_appears_in_the_document(self, client: FlaskClient) -> None:
        schemas = get(client, "/openapi.json")["components"]["schemas"]
        assert "discard_commits" in schemas["RequeueArgs"]["properties"]


class TestWorkStart:
    """A caller says the writing is finished, and the issue stops waiting.

    A new issue waits six hours after Jira created it, because a person writes an issue and
    then keeps editing it. This endpoint drops the wait on one issue. It starts no cycle.
    The worker claims the item on its next poll.

    The create time comes from the real clock rather than from ``SEEDED_NOW``. The schema
    reads :func:`datetime.datetime.now` through the model, so an item seeded in the past is
    never held.
    """

    @staticmethod
    def hold(records: MemoryRecordStore) -> None:
        """Make the seeded issue read queued, with a create time of now.

        :param records: The record store.
        """
        put_work(
            records,
            make_work_item(status=WorkItemStatus.QUEUED, leased=False).model_copy(
                update={"jira_created_at": dt.datetime.now(tz=dt.UTC)}
            ),
        )

    def test_a_held_item_stops_waiting(
        self,
        client: FlaskClient,
        records: MemoryRecordStore,
    ) -> None:
        """This is the whole endpoint. Everything else is a refusal."""
        self.hold(records)
        response = client.post(f"{PP}/work/{ISSUE_KEY}/start")
        assert response.status_code == 200, response.get_json()
        assert response.get_json()["skip_start_delay"] is True

    def test_the_read_endpoint_then_agrees(
        self,
        client: FlaskClient,
        records: MemoryRecordStore,
    ) -> None:
        """A write the next read cannot see is a write that reached no store."""
        self.hold(records)
        client.post(f"{PP}/work/{ISSUE_KEY}/start")
        assert get(client, f"/work/{ISSUE_KEY}")["skip_start_delay"] is True

    def test_the_status_does_not_move(
        self,
        client: FlaskClient,
        records: MemoryRecordStore,
    ) -> None:
        """The endpoint waives a wait. It claims nothing and it runs nothing."""
        self.hold(records)
        assert client.post(f"{PP}/work/{ISSUE_KEY}/start").get_json()["status"] == "queued"

    def test_an_unknown_issue_is_a_404(self, client: FlaskClient) -> None:
        """The request names an item that does not exist, so nothing can act on it."""
        assert client.post(f"{PP}/work/SOD-999/start").status_code == 404

    def test_an_item_that_is_not_queued_is_a_409(self, client: FlaskClient) -> None:
        """The seeded item is running. It names a real item and asks for an illegal change."""
        response = client.post(f"{PP}/work/{ISSUE_KEY}/start")
        assert response.status_code == 409
        assert "A start needs queued" in response.get_json()["message"]

    def test_a_get_is_not_allowed(self, client: FlaskClient) -> None:
        """A write behind a GET would run from a link, and this one leads to real spend."""
        assert status(client, f"/work/{ISSUE_KEY}/start") == 405

    def test_the_endpoint_appears_in_the_document(self, client: FlaskClient) -> None:
        """A write nobody documents is a write nobody audits."""
        paths = get(client, "/openapi.json")["paths"]
        assert "post" in paths[f"{DOC_PP}/work/{{issue_key}}/start"]


class TestTheCsrfExemption:
    """Cover the exemption the requeue endpoint needs, and its blast radius.

    :class:`flask_wtf.CSRFProtect` covers every blueprint, and an API client carries no
    token. So the work blueprint takes an explicit exemption. These tests hold that
    exemption to one blueprint. They do not make it safe. ``possible_todo.md`` records the
    authentication the route still needs.
    """

    @pytest.fixture
    def guarded(
        self,
        records: MemoryRecordStore,
        blobs: MemoryBlobStore,
        registry: TargetRegistry,
        no_config_file: Any,
    ) -> FlaskClient:
        """Return a client over an application with CSRF checking on.

        :param records: The record store.
        :param blobs: The blob store.
        :param registry: The target library.
        :param no_config_file: Keeps a developer's own config file out of the test.
        :returns: The client.
        """
        seed(records, blobs)
        put_work(records, make_work_item(status=WorkItemStatus.FAILED, leased=False))
        app = make_app(records, blobs, registry)
        app.config.update(WTF_CSRF_ENABLED=True)
        return app.test_client()

    def test_the_requeue_endpoint_takes_a_post_with_no_token(
        self,
        guarded: FlaskClient,
    ) -> None:
        """Without the exemption this answers 400, and no client could ever reach it."""
        assert guarded.post(f"{PP}/work/{ISSUE_KEY}/requeue").status_code == 200

    def test_the_start_endpoint_takes_a_post_with_no_token(
        self,
        guarded: FlaskClient,
    ) -> None:
        """Without the exemption this answers 400, and no client could ever reach it.

        The fixture seeds a failed item, so the handler refuses the start with a 409. That
        refusal is the proof. It comes from the handler, which means the request passed the
        token check.
        """
        assert guarded.post(f"{PP}/work/{ISSUE_KEY}/start").status_code == 409

    def test_the_ticket_endpoint_takes_a_post_with_no_token(self, guarded: FlaskClient) -> None:
        """The whole API is exempt, because the gate reads a bearer header and no cookie."""
        assert guarded.post(f"{PP}/targets/{TARGET_IDS[0]}/ticket").status_code in (
            200,
            409,
        )

    def test_the_extension_is_optional(self) -> None:
        """``register_api`` takes the extension as an argument, so it has to work without one.

        A caller that passes nothing gets an API with no exemption. Every read still
        answers, and the one write then refuses every client. That is the safe default for
        an embedder that wires its own protection.
        """
        app = Flask(__name__)
        app.config.update(API_TITLE="test", API_VERSION="1", OPENAPI_VERSION="3.1.0")
        register_api(Api(app), prefix=PREFIX)
        assert f"{API_NAME_PREFIX}work" in app.blueprints


class TestQuestions:
    def test_the_queue_holds_both_questions(self, client: FlaskClient) -> None:
        """One queue, whatever raised the question."""
        found = get(client, "/questions")
        assert len(found) == 2

    def test_a_status_filter_finds_the_open_question(self, client: FlaskClient) -> None:
        """That listing is the one a person works through."""
        found = get(client, "/questions", status="open")
        assert [question["id"] for question in found] == [OPEN_QUESTION_ID]

    def test_an_issue_key_reads_one_partition(self, client: FlaskClient) -> None:
        """No issue key reads the status index instead."""
        found = get(client, "/questions", issue_key=ISSUE_KEY)
        assert len(found) == 2

    def test_an_answered_question_carries_who_answered_it(self, client: FlaskClient) -> None:
        """An answer releases a blocked cycle, so it is worth attributing."""
        body = get(client, f"/questions/{ISSUE_KEY}/{ANSWERED_QUESTION_ID}")
        assert body["answer"] == "Push it."
        assert body["answered_by"] == "a person"

    def test_an_approval_question_offers_its_options(self, client: FlaskClient) -> None:
        """An approval gate asks a closed question, so the form shows buttons."""
        body = get(client, f"/questions/{ISSUE_KEY}/{OPEN_QUESTION_ID}")
        assert body["kind"] == "approval"
        assert body["options"] == ["yes", "no"]

    def test_an_unknown_question_is_a_404(self, client: FlaskClient) -> None:
        """The message names both the issue and the question."""
        response = client.get(f"{PP}/questions/{ISSUE_KEY}/nope")
        assert response.status_code == 404
        assert "nope" in response.get_json()["message"]


class TestTheApiWrites:
    """Hold the API to one write.

    The API was read only until the requeue endpoint landed. Each write is a decision rather
    than an accident, so this class names them and refuses every other one. A missed
    :class:`flask.views.MethodView` method would otherwise open a write path in silence.

    The ticket route is the widest of the three. It makes the worker write to a real Jira
    board, so it belongs on this list more than either of the others.
    """

    #: Every route the API may answer with something other than a read.
    WRITES = (
        f"{PREFIX}/projects/<project_id>/cycles/<cycle_id>/asks",
        f"{PREFIX}/projects/<project_id>/targets/<target_id>/ticket",
        f"{PREFIX}/projects/<project_id>/work/<issue_key>/rejections",
        f"{PREFIX}/projects/<project_id>/work/<issue_key>/requeue",
        f"{PREFIX}/projects/<project_id>/work/<issue_key>/start",
    )

    @pytest.mark.parametrize(
        "path",
        [
            "/project",
            f"/cycles/{CYCLE_ID}",
            f"/targets/{TARGET_IDS[0]}",
            f"/councils/{COUNCIL_ID}",
            f"/work/{ISSUE_KEY}",
            f"/questions/{ISSUE_KEY}/{OPEN_QUESTION_ID}",
        ],
    )
    def test_a_post_is_refused(self, client: FlaskClient, path: str) -> None:
        """Every other write goes through the loop, the worker, or an HTML form."""
        assert client.post(_url(path)).status_code == 405

    def test_no_other_route_answers_a_write(self, app: Flask) -> None:
        """One missed MethodView method would open a write path by accident."""
        wrote = [
            str(rule)
            for rule in app.url_map.iter_rules()
            if str(rule).startswith(PREFIX) and (rule.methods or set()) - {"GET", "HEAD", "OPTIONS"}
        ]
        assert sorted(wrote) == sorted(self.WRITES)


class TestTheOpenApiDocument:
    def test_the_document_renders(self, client: FlaskClient) -> None:
        """flask-smorest builds it from the schemas, so it cannot drift from them."""
        body = get(client, "/openapi.json")
        assert body["openapi"] == "3.1.0"
        assert body["info"]["title"] == "sodbreak"

    def test_every_blueprint_appears_as_a_tag(self, client: FlaskClient) -> None:
        """The tag carries the api prefix, because one application holds both halves."""
        tags = {tag["name"] for tag in get(client, "/openapi.json")["tags"]}
        assert tags == {f"{API_NAME_PREFIX}{name}" for name in BLUEPRINT_MODULES}

    def test_every_endpoint_appears_in_the_paths(self, client: FlaskClient) -> None:
        """A documented path carries the prefix, because the blueprints carry no prefix."""
        paths = get(client, "/openapi.json")["paths"]
        assert f"{PREFIX}/health" in paths
        assert f"{DOC_PP}/cycles/{{cycle_id}}/scorecard" in paths
        assert f"{DOC_PP}/councils/{{council_id}}/ballots/{{round_number}}" in paths

    def test_a_query_argument_is_documented(self, client: FlaskClient) -> None:
        """A caller reads the limit ceiling from the document rather than from a 422."""
        document = get(client, "/openapi.json")
        parameters = document["paths"][f"{DOC_PP}/cycles"]["get"]["parameters"]
        assert {parameter["name"] for parameter in parameters} == {"status", "limit"}

    def test_a_response_names_its_schema(self, client: FlaskClient) -> None:
        """That is what lets a later client generate itself from the document."""
        body = get(client, "/openapi.json")
        schema = body["paths"][f"{DOC_PP}/project"]["get"]["responses"]["200"]["content"][
            "application/json"
        ]["schema"]
        assert schema["$ref"].endswith("/ProjectState")
        assert "ProjectState" in body["components"]["schemas"]


class TestRejections:
    """``POST /work/<key>/rejections`` sends a delivered cycle back with a note."""

    @staticmethod
    def deliver(records: MemoryRecordStore) -> None:
        put_work(records, make_work_item(status=WorkItemStatus.DONE, leased=False))
        put_cycle(records, make_cycle())

    def test_a_rejection_returns_the_note_and_requeues(
        self, client: FlaskClient, records: MemoryRecordStore
    ) -> None:
        self.deliver(records)
        response = client.post(
            _url(f"/work/{ISSUE_KEY}/rejections"), json={"cycle_id": CYCLE_ID, "note": "wrong"}
        )
        assert response.status_code == 200, response.get_json()
        body = response.get_json()
        assert body["cycle_id"] == CYCLE_ID
        assert body["note"] == "wrong"
        assert body["by"] == DEV_USER
        assert get(client, f"/work/{ISSUE_KEY}")["status"] == "queued"
        assert get(client, f"/work/{ISSUE_KEY}")["discard_commits"] is True

    def test_the_listing_reads_it_back(
        self, client: FlaskClient, records: MemoryRecordStore
    ) -> None:
        self.deliver(records)
        client.post(_url(f"/work/{ISSUE_KEY}/rejections"), json={"cycle_id": CYCLE_ID, "note": "x"})
        listed = get(client, f"/work/{ISSUE_KEY}/rejections")
        assert [one["cycle_id"] for one in listed] == [CYCLE_ID]

    def test_the_cycle_then_carries_the_rejection(
        self, client: FlaskClient, records: MemoryRecordStore
    ) -> None:
        self.deliver(records)
        client.post(_url(f"/work/{ISSUE_KEY}/rejections"), json={"cycle_id": CYCLE_ID, "note": "x"})
        cycle = get(client, f"/cycles/{CYCLE_ID}")
        assert cycle["rejected_by"] == DEV_USER
        assert cycle["rejected_at"] is not None

    def test_an_unknown_item_is_a_404(self, client: FlaskClient) -> None:
        response = client.post(
            _url("/work/SOD-999/rejections"), json={"cycle_id": CYCLE_ID, "note": "x"}
        )
        assert response.status_code == 404

    def test_a_running_item_is_a_409(self, client: FlaskClient) -> None:
        response = client.post(
            _url(f"/work/{ISSUE_KEY}/rejections"), json={"cycle_id": CYCLE_ID, "note": "x"}
        )
        assert response.status_code == 409
        assert "needs done" in response.get_json()["message"]

    def test_a_missing_note_is_a_422(self, client: FlaskClient, records: MemoryRecordStore) -> None:
        self.deliver(records)
        response = client.post(_url(f"/work/{ISSUE_KEY}/rejections"), json={"cycle_id": CYCLE_ID})
        assert response.status_code == 422


class TestAsks:
    """``POST /cycles/<id>/asks`` queues one typed ask, and the GET lists them."""

    def test_an_ask_is_accepted_with_its_kind(self, client: FlaskClient) -> None:
        response = client.post(
            _url(f"/cycles/{CYCLE_ID}/asks"), json={"kind": "report", "message": "write it up"}
        )
        assert response.status_code == 202, response.get_json()
        body = response.get_json()
        assert body["kind"] == "report"
        assert body["status"] == "queued"
        assert body["asked_by"] == DEV_USER

    def test_the_kind_defaults_to_a_turn(self, client: FlaskClient) -> None:
        response = client.post(_url(f"/cycles/{CYCLE_ID}/asks"), json={"message": "fix it"})
        assert response.status_code == 202
        assert response.get_json()["kind"] == "turn"

    def test_the_listing_reads_them_back(self, client: FlaskClient) -> None:
        client.post(_url(f"/cycles/{CYCLE_ID}/asks"), json={"kind": "ops", "message": "check"})
        listed = get(client, f"/cycles/{CYCLE_ID}/asks")
        assert [one["kind"] for one in listed] == ["ops"]
        assert listed[0]["filed_issue_keys"] == []

    def test_a_second_waiting_ask_is_a_409(self, client: FlaskClient) -> None:
        client.post(_url(f"/cycles/{CYCLE_ID}/asks"), json={"message": "one"})
        response = client.post(_url(f"/cycles/{CYCLE_ID}/asks"), json={"message": "two"})
        assert response.status_code == 409

    def test_an_unknown_cycle_is_a_404(self, client: FlaskClient) -> None:
        response = client.post(_url("/cycles/cy-404/asks"), json={"message": "x"})
        assert response.status_code == 404

    def test_an_unknown_kind_is_a_422(self, client: FlaskClient) -> None:
        response = client.post(
            _url(f"/cycles/{CYCLE_ID}/asks"), json={"kind": "dance", "message": "x"}
        )
        assert response.status_code == 422

    def test_the_document_describes_both_routes(self, client: FlaskClient) -> None:
        paths = get(client, "/openapi.json")["paths"]
        assert "post" in paths[f"{DOC_PP}/cycles/{{cycle_id}}/asks"]
        assert "post" in paths[f"{DOC_PP}/work/{{issue_key}}/rejections"]


class TestProjectSpend:
    """A platform admin reads what one project spent, one row per UTC day."""

    def test_the_days_come_back_oldest_first(
        self, client: FlaskClient, records: MemoryRecordStore
    ) -> None:
        import datetime as dt

        from sodbreak.loop.spend import SpendLedger
        from sodbreak.models.usage import Usage

        ledger = SpendLedger(records, PROJECT_ID)
        now = dt.datetime.now(tz=dt.UTC)
        ledger.add(Usage(usd=1.0, requests=1), kind="cycle", at=now - dt.timedelta(days=1))
        ledger.add(Usage(usd=2.0, requests=2), kind="turn", at=now)
        body = get(client, f"/projects/{PROJECT_ID}/spend", days=7)
        assert [row["usd"] for row in body] == [1.0, 2.0]
        assert body[1]["runs"] == {"turn": 1}
        assert body[0]["project_id"] == PROJECT_ID

    def test_the_window_is_honoured(self, client: FlaskClient, records: MemoryRecordStore) -> None:
        import datetime as dt

        from sodbreak.loop.spend import SpendLedger
        from sodbreak.models.usage import Usage

        ledger = SpendLedger(records, PROJECT_ID)
        ledger.add(
            Usage(usd=1.0), kind="cycle", at=dt.datetime.now(tz=dt.UTC) - dt.timedelta(days=40)
        )
        assert get(client, f"/projects/{PROJECT_ID}/spend", days=30) == []
        assert len(get(client, f"/projects/{PROJECT_ID}/spend", days=60)) == 1

    def test_the_endpoint_is_in_the_document(self, client: FlaskClient) -> None:
        paths = get(client, "/openapi.json")["paths"]
        assert f"{DOC_PP}/spend" in paths
