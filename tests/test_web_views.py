"""Cover the HTML pages.

The tests assert on rendered text rather than on a handler return value. A page can hold a
template that raises, a ``url_for`` call that names a blueprint nobody registered, or a
field that no longer exists on a model. None of those show in a return value, and all three
reach a person as a 500.

Nine forms write. The question page answers a question. The dashboard decides a maturity
proposal. The work page and the cycle page both return a failed issue to the queue. The work
page also starts a held issue and releases a waiting one. The cycle page asks for another Act
turn. The target page asks sodbreak to file a Jira issue, and asks for a score of one target.
The target list asks for a score of every active target, and sets the maturity goal. Each one
arrives as a form post, and :class:`TestCsrf` proves the token is checked.

A filter is not a form. Both work page filters are links, and so are both target page
filters, so a person can bookmark one and none of them needs a token.

The application builder lives in ``tests/test_web_api.py``, so a page and an endpoint read
one configuration and one seeded store.
"""

from __future__ import annotations

import datetime as dt
from typing import TYPE_CHECKING, Any

import pytest
import time_machine

from sodbreak.loop.continuations import MAX_MESSAGE, ContinuationQueue
from sodbreak.models.cycle import CycleStatus, StageStatus
from sodbreak.models.score import MaturityMove
from sodbreak.models.usage import Usage
from sodbreak.models.work import (
    WAIT_LABEL,
    FrameworkTicket,
    QuestionStatus,
    TicketState,
    WorkItemStatus,
)
from sodbreak.models.worker import WorkerState
from sodbreak.storage.base import StorageError
from sodbreak.storage.keys import WORKER_PARTITION, report_blob_key
from sodbreak.storage.memory import MemoryBlobStore, MemoryRecordStore
from sodbreak.web.reader import StoreReader
from sodbreak.web.views import PLATFORM_VIEW_MODULES, PROJECT_VIEW_MODULES
from sodbreak.web.writer import TOKEN_MULTIPLIERS
from test_web_api import feedback_of, groom_of, make_app, writer_of
from test_web_reader import (
    ANSWERED_QUESTION_ID,
    COUNCIL_ID,
    CYCLE_ID,
    ERRAND_RUN_ID,
    ISSUE_KEY,
    OLD_CYCLE_ID,
    OPEN_QUESTION_ID,
    PROJECT_ID,
    SEEDED_NOW,
    STANDALONE_COUNCIL_ID,
    TARGET_IDS,
    make_beat,
    make_cycle,
    make_registry,
    make_stages,
    make_state,
    make_work_item,
    put_act_transcript,
    put_cycle,
    put_work,
    put_worker,
    seed,
)

if TYPE_CHECKING:
    from collections.abc import Iterator

    from flask import Flask
    from flask.testing import FlaskClient

    from sodbreak.targets.registry import TargetRegistry

#: Every project page sits under this prefix.
PP = f"/p/{PROJECT_ID}"

#: Every page a navigation link reaches. A link to a 500 is worse than no link.
PAGES = (
    f"{PP}/",
    f"{PP}/targets/",
    f"{PP}/targets/{TARGET_IDS[0]}",
    f"{PP}/targets/{TARGET_IDS[1]}",
    f"{PP}/cycles/",
    f"{PP}/cycles/{CYCLE_ID}",
    f"{PP}/cycles/{CYCLE_ID}/stages/2/transcript",
    f"{PP}/cycles/{CYCLE_ID}/turns",
    f"{PP}/councils/{COUNCIL_ID}",
    f"{PP}/councils/{COUNCIL_ID}/transcript",
    f"{PP}/work/",
    f"{PP}/work/{ISSUE_KEY}",
    f"{PP}/questions/",
    f"{PP}/questions/{ISSUE_KEY}/{OPEN_QUESTION_ID}",
    f"{PP}/settings/",
)

#: One complete ``[providers]`` entry, used by the settings tests.
VLLM = {
    "kind": "openai-compatible",
    "base_url": "http://vllm.internal:8000/v1",
    "model": "vllm:qwen3-coder-30b",
}

#: The Jira coordinates a configured project carries. Every one is private, so a tracked
#: file leaves it blank and the example value never names a real board.
TICKET_JIRA = {"project_key": "ABC", "epic": "ABC-12", "framework_type": "Task"}

#: A value no provider would accept. It stands in for a key, so a test can assert that the
#: page never carries it.
FAKE_KEY = "not-a-real-testing-credential"


@pytest.fixture(autouse=True)
def seeded_clock() -> Iterator[time_machine.Coordinates]:
    """Freeze the clock at the moment the seeded store describes.

    A page reads the real clock and compares it to a record. The seeded question expires one
    day after :data:`SEEDED_NOW`, so the answer form disappeared once the real date passed
    that. One frozen clock removes the whole class of failure, because the store and the page
    then read one moment.

    :returns: The time-machine traveller.
    """
    with time_machine.travel(SEEDED_NOW, tick=False) as traveller:
        yield traveller


@pytest.fixture
def records() -> MemoryRecordStore:
    """Return an empty record store.

    :returns: The store.
    """
    return MemoryRecordStore()


@pytest.fixture
def blobs() -> MemoryBlobStore:
    """Return an empty blob store.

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
    """Return an application over the seeded stores, with CSRF off.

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
    """Return a client over the seeded application.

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


def page(client: FlaskClient, path: str, **query: Any) -> str:
    """Render one page and return its text.

    :param client: The test client.
    :param path: The path.
    :param query: The query arguments.
    :returns: The rendered page.
    """
    response = client.get(path, query_string=query)
    assert response.status_code == 200, response.text
    return response.text


def _refuse_get(pk: str, sk: str) -> Any:
    """Stand in for :meth:`MemoryRecordStore.get` on a store that does not answer.

    Every page that reads one record by key goes through ``get``, so this is the narrowest
    way to make a store quiet without touching the queries a listing runs.

    :param pk: The partition key, which this never reads.
    :param sk: The sort key, which this never reads.
    :raises StorageError: Always.
    """
    raise StorageError("the table is gone")


class TestEveryPageRenders:
    @pytest.mark.parametrize("path", PAGES)
    def test_a_seeded_page_renders(self, client: FlaskClient, path: str) -> None:
        """A template that raises reaches a person as a 500, not as a return value."""
        assert page(client, path) != ""

    @pytest.mark.parametrize(
        "path", [f"{PP}/", f"{PP}/targets/", f"{PP}/cycles/", f"{PP}/work/", f"{PP}/questions/"]
    )
    def test_a_listing_renders_before_anything_is_recorded(
        self,
        bare: FlaskClient,
        path: str,
    ) -> None:
        """A new install shows an empty page rather than an error."""
        assert page(bare, path) != ""

    def test_every_view_module_registers_a_blueprint(self, app: Flask) -> None:
        """A module added to the tuple and never registered would 404 every page it owns."""
        registered = set(app.blueprints)
        assert set(PROJECT_VIEW_MODULES + PLATFORM_VIEW_MODULES) <= registered

    def test_every_page_carries_the_navigation(self, client: FlaskClient) -> None:
        """One broken ``url_for`` in the header would break every page at once."""
        body = page(client, f"{PP}/")
        for href in (f"{PP}/targets/", f"{PP}/cycles/", f"{PP}/work/", f"{PP}/questions/"):
            assert href in body


class TestDashboard:
    def test_the_page_shows_one_row_per_maturity_band(self, client: FlaskClient) -> None:
        """A band rather than one average, so a promotion does not read as a collapse."""
        body = page(client, f"{PP}/")
        assert "maturity=1" in body
        assert "maturity=5" in body

    def test_the_heading_shows_the_project_maturity(self, client: FlaskClient) -> None:
        """It is the one number the whole loop steers."""
        assert "Maturity 2" in page(client, f"{PP}/")

    def test_the_page_shows_the_waiting_proposal(self, client: FlaskClient) -> None:
        """Promotion is the one decision with no undo that matters."""
        body = page(client, f"{PP}/")
        assert "Confirm the change" in body
        assert "Leave the maturity alone" in body

    def test_the_page_offers_no_decision_when_none_waits(self, bare: FlaskClient) -> None:
        """A button that decides nothing is a button that confuses somebody."""
        assert "Confirm the change" not in page(bare, f"{PP}/")

    def test_the_page_lists_the_recent_cycles(self, client: FlaskClient) -> None:
        """A person reads the cycle list before reading one cycle."""
        body = page(client, f"{PP}/")
        assert CYCLE_ID in body
        assert OLD_CYCLE_ID in body

    def test_the_header_counts_the_open_questions(self, client: FlaskClient) -> None:
        """A blocked cycle clears only when a person answers, so the count is the prompt."""
        assert 'class="badge"' in page(client, f"{PP}/")

    def test_the_header_hides_a_zero_count(self, bare: FlaskClient) -> None:
        """A badge reading zero is noise."""
        assert 'class="badge"' not in page(bare, f"{PP}/")


class TestTheWorkerBadge:
    """Whether a worker runs, on every page.

    The web process shares nothing with the worker but the two stores. So an empty queue
    and a dead worker look the same on every other page, and a work item sitting at
    ``queued`` says nothing about whether anything will take it.
    """

    @pytest.mark.parametrize(
        "path",
        [
            f"{PP}/",
            f"{PP}/targets/",
            f"{PP}/cycles/",
            f"{PP}/work/",
            f"{PP}/questions/",
            f"{PP}/settings/",
        ],
    )
    def test_every_page_carries_the_badge(self, client: FlaskClient, path: str) -> None:
        """A person reading one page should not have to visit another to learn this.

        The list is the navigation, rather than :data:`PAGES`. An htmx fragment renders no
        header, because it replaces one element inside a page that already has one.
        """
        assert "worker: idle" in page(client, path)

    def test_a_waiting_worker_reads_as_idle(self, client: FlaskClient) -> None:
        body = page(client, f"{PP}/")
        assert 'class="tag ok"' in body
        assert "worker: idle" in body

    def test_a_working_worker_reads_as_running(
        self,
        client: FlaskClient,
        records: MemoryRecordStore,
    ) -> None:
        put_worker(records, make_beat(state=WorkerState.RUNNING, issue_key=ISSUE_KEY))
        body = page(client, f"{PP}/")
        assert "worker: running" in body
        assert ISSUE_KEY in body

    def test_a_worker_that_stopped_writing_reads_as_down(
        self,
        client: FlaskClient,
        seeded_clock: time_machine.Coordinates,
    ) -> None:
        """This is the whole point. The queue looks the same either way."""
        seeded_clock.shift(dt.timedelta(days=1))
        body = page(client, f"{PP}/")
        assert "worker: down" in body
        assert 'class="tag bad"' in body

    def test_a_dead_worker_shows_what_killed_it(
        self,
        client: FlaskClient,
        records: MemoryRecordStore,
        seeded_clock: time_machine.Coordinates,
    ) -> None:
        """The word down alone sends a person to the container logs for no reason."""
        put_worker(records, make_beat(note="JiraError: the name does not resolve"))
        seeded_clock.shift(dt.timedelta(days=1))
        assert "the name does not resolve" in page(client, f"{PP}/")

    def test_an_empty_store_reads_as_none(self, bare: FlaskClient) -> None:
        """Nothing has ever run here, which is not the same as a death."""
        assert "worker: none" in page(bare, f"{PP}/")

    def test_a_store_that_does_not_answer_reads_as_unknown(
        self,
        client: FlaskClient,
        records: MemoryRecordStore,
    ) -> None:
        """An error page renders through the same processor, so a raise would hide the first."""
        answers = records.query

        def refuse(pk: str, sk_prefix: str | None = None, limit: int | None = None) -> Any:
            if pk == WORKER_PARTITION:
                raise StorageError("the table is gone")
            return answers(pk, sk_prefix=sk_prefix, limit=limit)

        records.query = refuse  # type: ignore[method-assign]
        body = page(client, f"{PP}/")
        assert "worker: unknown" in body
        assert 'class="tag warn"' in body


class TestTheQueueSwitch:
    """The one control that stops the loop without stopping a process.

    A person who has to stop the work has two other options, and both are worse. Scaling the
    deployment to nothing kills a cycle in the middle, and waiting for a cycle to end gives
    no guarantee the next one will not start first. So this toggle has to hold, and the page
    has to say plainly what it holds and what it does not.
    """

    def test_the_dashboard_offers_the_pause(self, client: FlaskClient) -> None:
        assert "Pause the queue" in page(client, f"{PP}/")

    def test_a_running_queue_offers_no_resume(self, client: FlaskClient) -> None:
        """A button that changes nothing is a button that confuses somebody."""
        assert "Resume the queue" not in page(client, f"{PP}/")

    def test_the_page_says_a_running_cycle_finishes(self, client: FlaskClient) -> None:
        """A person pressing this needs to know what it does not stop before pressing it."""
        assert "does not stop a cycle that is already running" in page(client, f"{PP}/")

    def test_a_pause_lands_on_the_project(
        self,
        client: FlaskClient,
        records: MemoryRecordStore,
    ) -> None:
        """The worker reads the record. Nothing on this page reaches a worker directly."""
        response = client.post(f"{PP}/project/pause", data={"pause": "Pause the queue"})
        assert response.status_code == 302
        reader = StoreReader(records=records, blobs=MemoryBlobStore(), project_id=PROJECT_ID)
        assert reader.project().queue_paused is True

    def test_a_pause_says_so(self, client: FlaskClient) -> None:
        """The redirect is the only answer a form gets, so the flash carries the outcome."""
        client.post(f"{PP}/project/pause", data={"pause": "Pause the queue"})
        assert "the queue is paused" in page(client, f"{PP}/")

    def test_a_paused_dashboard_offers_the_resume(self, client: FlaskClient) -> None:
        client.post(f"{PP}/project/pause", data={"pause": "Pause the queue"})
        body = page(client, f"{PP}/")
        assert "Resume the queue" in body
        assert "Pause the queue" not in body

    def test_a_paused_dashboard_names_who_paused_it(self, client: FlaskClient) -> None:
        """A queue that stopped working needs an account of who stopped it."""
        client.post(f"{PP}/project/pause", data={"pause": "Pause the queue"})
        assert "Paused by dev@example.invalid" in page(client, f"{PP}/")

    def test_a_resume_clears_the_switch(
        self,
        client: FlaskClient,
        records: MemoryRecordStore,
    ) -> None:
        client.post(f"{PP}/project/pause", data={"pause": "Pause the queue"})
        client.post(f"{PP}/project/pause", data={"resume": "Resume the queue"})
        reader = StoreReader(records=records, blobs=MemoryBlobStore(), project_id=PROJECT_ID)
        assert reader.project().queue_paused is False

    def test_a_resume_says_so(self, client: FlaskClient) -> None:
        client.post(f"{PP}/project/pause", data={"pause": "Pause the queue"})
        client.post(f"{PP}/project/pause", data={"resume": "Resume the queue"})
        assert "the queue is running" in page(client, f"{PP}/")

    def test_a_post_that_names_no_button_changes_nothing(
        self,
        client: FlaskClient,
        records: MemoryRecordStore,
    ) -> None:
        """A replayed form with no button value must not stop the work."""
        client.post(f"{PP}/project/pause", data={})
        reader = StoreReader(records=records, blobs=MemoryBlobStore(), project_id=PROJECT_ID)
        assert reader.project().queue_paused is False

    def test_a_pause_with_no_project_record_still_holds(self, bare: FlaskClient) -> None:
        """A person may stop a new install before its first cycle has ever run."""
        bare.post(f"{PP}/project/pause", data={"pause": "Pause the queue"})
        assert "Resume the queue" in page(bare, f"{PP}/")

    def test_the_pause_leaves_the_proposal_alone(self, client: FlaskClient) -> None:
        """Holding the queue is not a decision about the maturity."""
        client.post(f"{PP}/project/pause", data={"pause": "Pause the queue"})
        assert "Confirm the change" in page(client, f"{PP}/")

    def test_a_lost_race_reaches_the_page(
        self,
        client: FlaskClient,
        records: MemoryRecordStore,
    ) -> None:
        """A cycle writing in the same moment carries streaks this write would drop.

        A person then has to learn that the switch did not move. A silent redirect to a page
        still reading `Pause the queue` would read as a page that did not refresh.
        """
        records.put_if_unchanged = lambda *_args: False  # type: ignore[method-assign]
        client.post(f"{PP}/project/pause", data={"pause": "Pause the queue"})
        assert "another writer changed the project" in page(client, f"{PP}/")

    def test_a_stale_form_changes_nothing(
        self,
        records: MemoryRecordStore,
        blobs: MemoryBlobStore,
        registry: TargetRegistry,
        no_config_file: Any,
    ) -> None:
        """Two layers guard this write, and this test removes the outer one.

        ``CSRFProtect`` refuses the request before the handler runs. Exempting the route
        proves the handler's own check still refuses, and that stopping the whole queue
        cannot happen on a form with no token.
        """
        seed(records, blobs)
        app = make_app(records, blobs, registry)
        app.config.update(WTF_CSRF_ENABLED=True)
        app.extensions["csrf"].exempt("sodbreak.web.views.dashboard.pause")
        response = app.test_client().post(
            f"{PP}/project/pause",
            data={"pause": "Pause the queue"},
            follow_redirects=True,
        )
        assert "that form is stale" in response.text
        reader = StoreReader(records=records, blobs=MemoryBlobStore(), project_id=PROJECT_ID)
        assert reader.project().queue_paused is False


class TestThePausedBadge:
    """The header badge, because a paused queue looks exactly like an empty one.

    Every other page shows work items sitting at ``queued`` and a worker reading ``idle``.
    Neither says whether anything will ever take them. This badge is the only place that
    distinction appears away from the dashboard.
    """

    @pytest.mark.parametrize(
        "path",
        [
            f"{PP}/",
            f"{PP}/targets/",
            f"{PP}/cycles/",
            f"{PP}/work/",
            f"{PP}/questions/",
            f"{PP}/settings/",
        ],
    )
    def test_every_page_carries_the_badge(self, client: FlaskClient, path: str) -> None:
        """A person reading the work list should not have to visit the dashboard to learn it."""
        client.post(f"{PP}/project/pause", data={"pause": "Pause the queue"})
        assert "queue: paused" in page(client, path)

    def test_a_running_queue_shows_no_badge(self, client: FlaskClient) -> None:
        """The normal case is the quiet one. A badge on every page would read as noise."""
        assert "queue: paused" not in page(client, f"{PP}/")

    def test_a_resumed_queue_drops_the_badge(self, client: FlaskClient) -> None:
        client.post(f"{PP}/project/pause", data={"pause": "Pause the queue"})
        client.post(f"{PP}/project/pause", data={"resume": "Resume the queue"})
        assert "queue: paused" not in page(client, f"{PP}/")

    def test_a_store_that_does_not_answer_shows_no_badge(
        self,
        client: FlaskClient,
        records: MemoryRecordStore,
    ) -> None:
        """An error page renders through the same processor, so a raise would hide the first."""
        records.get = _refuse_get  # type: ignore[method-assign]
        assert "queue: paused" not in page(client, f"{PP}/settings/")


class TestProposalDecision:
    def test_a_confirm_raises_the_maturity(
        self,
        client: FlaskClient,
        records: MemoryRecordStore,
    ) -> None:
        """The dashboard is where a person carries out the promotion."""
        response = client.post(f"{PP}/project/proposal", data={"confirm": "Confirm the change"})
        assert response.status_code == 302
        reader = StoreReader(records=records, blobs=MemoryBlobStore(), project_id=PROJECT_ID)
        assert reader.project().maturity == 3

    def test_a_refusal_leaves_the_maturity_alone(
        self,
        client: FlaskClient,
        records: MemoryRecordStore,
    ) -> None:
        """A refusal is recorded too, because the next cycle may raise it again."""
        client.post(f"{PP}/project/proposal", data={"reject": "Leave the maturity alone"})
        reader = StoreReader(records=records, blobs=MemoryBlobStore(), project_id=PROJECT_ID)
        state = reader.project()
        assert state.maturity == 2
        assert state.proposal is not None
        assert state.proposal.move is MaturityMove.HOLD

    def test_a_refusal_stops_the_dashboard_asking(self, client: FlaskClient) -> None:
        """An answered question should not keep asking itself."""
        client.post(f"{PP}/project/proposal", data={"reject": "Leave the maturity alone"})
        assert "Confirm the change" not in page(client, f"{PP}/")

    def test_a_post_that_names_no_button_decides_nothing(
        self,
        client: FlaskClient,
        records: MemoryRecordStore,
    ) -> None:
        """A replayed form with no button value must not promote anything."""
        client.post(f"{PP}/project/proposal", data={})
        reader = StoreReader(records=records, blobs=MemoryBlobStore(), project_id=PROJECT_ID)
        assert reader.project().maturity == 2

    def test_a_decision_with_no_project_record_flashes_the_reason(
        self,
        bare: FlaskClient,
    ) -> None:
        """A person reads one sentence rather than a traceback."""
        bare.post(f"{PP}/project/proposal", data={"confirm": "Confirm the change"})
        assert "no project record exists" in page(bare, f"{PP}/")

    def test_a_second_confirm_is_refused(self, client: FlaskClient) -> None:
        """The proposal applied once, and a repeat must not raise the maturity twice."""
        client.post(f"{PP}/project/proposal", data={"confirm": "Confirm the change"})
        client.post(f"{PP}/project/proposal", data={"confirm": "Confirm the change"})
        assert "already applied" in page(client, f"{PP}/")


class TestTargets:
    def test_the_listing_shows_every_target(self, client: FlaskClient) -> None:
        """The library loads at startup, so this page reads no record."""
        body = page(client, f"{PP}/targets/")
        for target_id in TARGET_IDS:
            assert target_id in body

    def test_a_maturity_filter_narrows_the_listing(self, client: FlaskClient) -> None:
        """The filter links on the page carry it, so a person needs no form."""
        body = page(client, f"{PP}/targets/", maturity=2)
        assert TARGET_IDS[2] not in body

    def test_a_tag_filter_narrows_the_listing(self, client: FlaskClient) -> None:
        """A Target is unhashable, so this filter has to match on the id."""
        body = page(client, f"{PP}/targets/", tag="operations")
        assert TARGET_IDS[2] in body
        assert TARGET_IDS[0] not in body

    def test_the_two_filters_combine(self, client: FlaskClient) -> None:
        """A tag and a maturity together can match nothing, which is a page not an error."""
        assert TARGET_IDS[2] not in page(client, f"{PP}/targets/", maturity=2, tag="operations")

    def test_a_bad_maturity_value_is_ignored(self, client: FlaskClient) -> None:
        """A hand edited query string must not 500 a page."""
        assert page(client, f"{PP}/targets/", maturity="nonsense") != ""

    def test_a_detail_page_shows_the_rubric_and_the_verdict(self, client: FlaskClient) -> None:
        """The rubric is what a ballot picks a level from."""
        body = page(client, f"{PP}/targets/{TARGET_IDS[0]}")
        assert "all" in body
        assert "src/demo.py" in body

    def test_a_detail_page_renders_the_body_as_text(self, client: FlaskClient) -> None:
        """A later phase may load a target from a repository under development."""
        assert "## Intent" in page(client, f"{PP}/targets/{TARGET_IDS[0]}")

    def test_an_unknown_target_renders_the_error_page(self, client: FlaskClient) -> None:
        """A 404 page keeps the navigation, so a person is not stranded."""
        response = client.get(f"{PP}/targets/nope")
        assert response.status_code == 404
        assert "Dashboard" in response.text


class TestTheTargetTicket:
    """Cover the drafted Jira issue, and the button that requests it.

    The seeded store holds one failing target and one passing one, so both branches of the
    section read from the same example. The channel carries no queue, so no test here
    reaches a Jira board.
    """

    #: The target the seeded store scores below the pass level.
    FAILING = TARGET_IDS[1]

    #: A rejection body of the shape a project with mandatory fields returns.
    REJECTION = (
        "The project refused the create. customfield_10100 Component is required. "
        "customfield_10200 Team is required. customfield_10300 Sprint is required."
    )

    def configured(
        self,
        records: MemoryRecordStore,
        blobs: MemoryBlobStore,
        registry: TargetRegistry,
        **jira: Any,
    ) -> Flask:
        """Return an application whose Jira coordinates are set.

        :param records: The record store.
        :param blobs: The blob store.
        :param registry: The target library.
        :param jira: Values that replace the defaults in the ``[jira]`` section.
        :returns: The application.
        """
        seed(records, blobs)
        values = dict(TICKET_JIRA)
        values.update(jira)
        return make_app(records, blobs, registry, jira=values)

    def save_ticket(self, app: Flask, **changes: Any) -> None:
        """Write one ticket record for the failing target.

        :param app: The application.
        :param changes: Values that replace the defaults on the ticket.
        """
        groom_of(app).save(
            FrameworkTicket(project_id=PROJECT_ID, target_id=self.FAILING, **changes)
        )

    def test_a_failing_target_shows_the_draft(self, client: FlaskClient) -> None:
        """The preview and the filed issue are the same bytes, so the page shows both parts."""
        body = page(client, f"{PP}/targets/{self.FAILING}")
        assert "File this issue" in body
        assert f"sbstandard:{self.FAILING}" in body
        assert "level 2" in body

    def test_a_passing_target_shows_no_button(self, client: FlaskClient) -> None:
        """A target that meets the pass level needs no work, and that is an answer."""
        body = page(client, f"{PP}/targets/{TARGET_IDS[0]}")
        assert "File this issue" not in body
        assert "needs no issue" in body

    def test_an_unscored_target_says_so(self, client: FlaskClient) -> None:
        """No verdict counts as passing, so the page must not offer a draft of nothing."""
        body = page(client, f"{PP}/targets/{TARGET_IDS[2]}")
        assert "File this issue" not in body
        assert "nothing to write about" in body

    def test_an_unconfigured_project_names_what_is_absent(self, client: FlaskClient) -> None:
        """Every Jira coordinate is private, so a tracked file leaves all three blank."""
        body = page(client, f"{PP}/targets/{self.FAILING}")
        assert "jira.project_key" in body
        assert "config/sodbreak.local.toml" in body

    def test_a_configured_project_names_no_absent_setting(
        self,
        records: MemoryRecordStore,
        blobs: MemoryBlobStore,
        registry: TargetRegistry,
        no_config_file: Any,
    ) -> None:
        """The same page must stop warning once the three values are set."""
        app = self.configured(records, blobs, registry)
        body = page(app.test_client(), f"{PP}/targets/{self.FAILING}")
        assert "is empty" not in body
        assert "ABC-12" in body

    def test_a_filed_record_shows_the_key_and_no_button(
        self,
        records: MemoryRecordStore,
        blobs: MemoryBlobStore,
        registry: TargetRegistry,
        no_config_file: Any,
    ) -> None:
        """A second issue for one target is a duplicate, so the button has to go."""
        app = self.configured(records, blobs, registry)
        self.save_ticket(
            app,
            state=TicketState.FILED,
            issue_key="ABC-401",
            issue_url="https://jira.example.invalid/browse/ABC-401",
        )
        body = page(app.test_client(), f"{PP}/targets/{self.FAILING}")
        assert "ABC-401" in body
        assert "File this issue" not in body

    def test_a_closed_record_states_the_window(
        self,
        records: MemoryRecordStore,
        blobs: MemoryBlobStore,
        registry: TargetRegistry,
        no_config_file: Any,
    ) -> None:
        """A person is informed of the refile window and never blocked by it."""
        app = self.configured(records, blobs, registry, refile_after_days=180)
        self.save_ticket(
            app,
            state=TicketState.CLOSED,
            issue_key="ABC-401",
            closed_at=SEEDED_NOW - dt.timedelta(days=30),
        )
        body = page(app.test_client(), f"{PP}/targets/{self.FAILING}")
        assert "150 more days" in body
        assert "File this issue" in body

    def test_a_failed_record_renders_the_whole_rejection(
        self,
        records: MemoryRecordStore,
        blobs: MemoryBlobStore,
        registry: TargetRegistry,
        no_config_file: Any,
    ) -> None:
        """The mandatory field list is the only way a person learns what the board wants."""
        app = self.configured(records, blobs, registry)
        self.save_ticket(app, state=TicketState.FAILED, error=self.REJECTION)
        body = page(app.test_client(), f"{PP}/targets/{self.FAILING}")
        assert self.REJECTION in body
        assert "File this issue" in body

    def test_the_rejection_is_the_last_thing_on_the_page(
        self,
        records: MemoryRecordStore,
        blobs: MemoryBlobStore,
        registry: TargetRegistry,
        no_config_file: Any,
    ) -> None:
        """A person reading a failure should not have to scroll past the rubric to find it."""
        app = self.configured(records, blobs, registry)
        self.save_ticket(app, state=TicketState.FAILED, error=self.REJECTION)
        body = page(app.test_client(), f"{PP}/targets/{self.FAILING}")
        assert body.index(self.REJECTION) > body.index("## Intent")

    def test_the_auto_flag_says_the_worker_files_it(
        self,
        records: MemoryRecordStore,
        blobs: MemoryBlobStore,
        registry: TargetRegistry,
        no_config_file: Any,
    ) -> None:
        """The flag is the whole difference between a draft and a filing."""
        app = self.configured(records, blobs, registry, auto_file_framework=True)
        assert "jira.auto_file_framework" in page(app.test_client(), f"{PP}/targets/{self.FAILING}")

    def test_the_listing_shows_the_ticket_state(
        self,
        records: MemoryRecordStore,
        blobs: MemoryBlobStore,
        registry: TargetRegistry,
        no_config_file: Any,
    ) -> None:
        """One column lets a person read the whole board at once."""
        app = self.configured(records, blobs, registry)
        self.save_ticket(app, state=TicketState.FILED, issue_key="ABC-401")
        assert "ABC-401" in page(app.test_client(), f"{PP}/targets/")

    def test_the_button_records_a_request(
        self,
        records: MemoryRecordStore,
        blobs: MemoryBlobStore,
        registry: TargetRegistry,
        no_config_file: Any,
    ) -> None:
        """The page writes a record. The worker reaches the Jira board, and nothing else does."""
        app = self.configured(records, blobs, registry)
        client = app.test_client()
        response = client.post(f"{PP}/targets/{self.FAILING}/ticket")
        assert response.status_code == 302
        held = groom_of(app).get(self.FAILING)
        assert held is not None
        assert held.state is TicketState.REQUESTED
        assert "will file the issue" in client.get(f"{PP}/targets/{self.FAILING}").text

    def test_a_passing_target_refuses_the_post(self, client: FlaskClient) -> None:
        """A stale page shows the button after a cycle raised the target."""
        response = client.post(f"{PP}/targets/{TARGET_IDS[0]}/ticket", follow_redirects=True)
        assert response.status_code == 200
        assert "does not fail right now" in response.text

    def test_an_unknown_target_refuses_the_post(self, client: FlaskClient) -> None:
        """An id nobody loaded names no policy, so there is nothing to write about."""
        assert client.post(f"{PP}/targets/nope/ticket", follow_redirects=True).status_code == 404


class TestTheScoreButtons:
    """Cover the two asks for a score, one per target and one for the whole registry.

    Neither press runs a council. A council runs for minutes and a page answers in
    milliseconds, so both write a record that a worker claims on its next idle poll.
    :mod:`tests.test_loop_scoring_requests` covers the queue itself.
    """

    def scores(self, app: Flask) -> list[Any]:
        """Read every score asked of the seeded project.

        :param app: The application.
        :returns: The requests, newest first.
        """
        return writer_of(app).scores.pending()

    def test_the_detail_page_offers_a_score(self, client: FlaskClient) -> None:
        """Every target gets the button, because a passing one is what somebody doubts."""
        assert "Score this target now" in page(client, f"{PP}/targets/{TARGET_IDS[0]}")

    def test_the_listing_offers_a_sweep(self, client: FlaskClient) -> None:
        assert "Score every active target" in page(client, f"{PP}/targets/")

    def test_the_listing_says_how_many_the_sweep_covers(self, client: FlaskClient) -> None:
        """A press that runs one council per active target has to state the size first."""
        body = page(client, f"{PP}/targets/")
        assert "2 targets are active at maturity 2" in body

    def test_one_press_records_one_ask(self, app: Flask) -> None:
        """The page writes a record. The worker runs the councils, and nothing else does."""
        response = app.test_client().post(f"{PP}/targets/{TARGET_IDS[0]}/score")
        assert response.status_code == 302
        assert [one.target_id for one in self.scores(app)] == [TARGET_IDS[0]]

    def test_the_press_says_what_happens_next(self, app: Flask) -> None:
        """A person who presses and sees no verdict move needs to know a worker runs it."""
        response = app.test_client().post(
            f"{PP}/targets/{TARGET_IDS[0]}/score", follow_redirects=True
        )
        assert "next idle poll" in response.text

    def test_the_page_then_says_the_score_is_asked_for(self, app: Flask) -> None:
        """A second button on a reload would read as though the first press did nothing."""
        client = app.test_client()
        client.post(f"{PP}/targets/{TARGET_IDS[0]}/score")
        body = page(client, f"{PP}/targets/{TARGET_IDS[0]}")
        assert "will score this target" in body
        assert "Score this target now" not in body

    def test_the_sweep_records_one_ask_for_every_target(self, app: Flask) -> None:
        """One record covers the sweep, because the worker reads the maturity when it runs."""
        response = app.test_client().post(f"{PP}/targets/score")
        assert response.status_code == 302
        assert [one.target_id for one in self.scores(app)] == ["ALL"]

    def test_the_sweep_is_not_one_target(self, app: Flask) -> None:
        """A sweep and a single target occupy different slots, so neither cancels the other."""
        client = app.test_client()
        client.post(f"{PP}/targets/score")
        client.post(f"{PP}/targets/{TARGET_IDS[0]}/score")
        assert len(self.scores(app)) == 2

    def test_a_second_press_queues_no_second_run(self, app: Flask) -> None:
        """Two councils on one unchanged tree would bill twice and answer once."""
        client = app.test_client()
        client.post(f"{PP}/targets/{TARGET_IDS[0]}/score")
        client.post(f"{PP}/targets/{TARGET_IDS[0]}/score")
        assert len(self.scores(app)) == 1

    def test_the_listing_shows_the_ask(self, app: Flask) -> None:
        """One column lets a person read the whole board at once."""
        client = app.test_client()
        client.post(f"{PP}/targets/{TARGET_IDS[0]}/score")
        assert "score-queued" in page(client, f"{PP}/targets/")

    def test_an_unknown_target_refuses_the_post(self, client: FlaskClient) -> None:
        """An id nobody loaded names no policy, so a council would read nothing."""
        assert client.post(f"{PP}/targets/nope/score").status_code == 404

    def test_the_sweep_path_is_not_a_target(self, client: FlaskClient) -> None:
        """``/targets/score`` posts the sweep, and no target may shadow that route."""
        assert client.post(f"{PP}/targets/score").status_code == 302


class TestTheMaturityGoal:
    """Cover the widest write the web process owns.

    Maturity decides which targets are active, so it decides what the councils score, what
    the quorum counts, and which failures the groom files an issue for.
    """

    def read_maturity(self, records: MemoryRecordStore) -> int:
        """Read the stored project maturity.

        :param records: The record store.
        :returns: The maturity.
        """
        return (
            StoreReader(records=records, blobs=MemoryBlobStore(), project_id=PROJECT_ID)
            .project()
            .maturity
        )

    def test_the_listing_offers_the_goal(self, client: FlaskClient) -> None:
        assert "Maturity goal" in page(client, f"{PP}/targets/")

    def test_the_field_shows_the_stored_level(self, client: FlaskClient) -> None:
        """A person who filtered the list must not then move the goal by accident."""
        body = page(client, f"{PP}/targets/", maturity=1)
        assert '<option selected value="2">' in body

    def test_a_post_moves_the_goal(self, app: Flask, records: MemoryRecordStore) -> None:
        response = app.test_client().post(f"{PP}/targets/maturity", data={"maturity": "5"})
        assert response.status_code == 302
        assert self.read_maturity(records) == 5

    def test_the_flash_says_what_a_rise_does(self, app: Flask) -> None:
        """A newly activated target reads level 1 until a council scores it."""
        response = app.test_client().post(
            f"{PP}/targets/maturity", data={"maturity": "5"}, follow_redirects=True
        )
        assert "reads level 1 until a council scores it" in response.text

    def test_the_flash_says_the_rule_still_moves_it(self, app: Flask) -> None:
        """A person who sets a goal and watches it move needs to know what moved it."""
        response = app.test_client().post(
            f"{PP}/targets/maturity", data={"maturity": "5"}, follow_redirects=True
        )
        assert "promotion rule still proposes" in response.text

    def test_a_rise_widens_the_active_set(self, app: Flask) -> None:
        """This is the whole point of the dial, so the page has to show it moved."""
        client = app.test_client()
        client.post(f"{PP}/targets/maturity", data={"maturity": "5"})
        assert "3 targets are active at maturity 5" in page(client, f"{PP}/targets/")

    def test_a_level_outside_the_range_is_refused(
        self, app: Flask, records: MemoryRecordStore
    ) -> None:
        """The select cannot send this. A hand written post is not a select."""
        response = app.test_client().post(
            f"{PP}/targets/maturity", data={"maturity": "99"}, follow_redirects=True
        )
        assert "that form is stale" in response.text
        assert self.read_maturity(records) == 2

    def test_a_missing_level_is_refused(self, app: Flask, records: MemoryRecordStore) -> None:
        assert app.test_client().post(f"{PP}/targets/maturity", data={}).status_code == 302
        assert self.read_maturity(records) == 2

    def test_the_open_proposal_survives(self, app: Flask, records: MemoryRecordStore) -> None:
        """The promotion rule owns the proposal. A goal change is not a decision on it."""
        app.test_client().post(f"{PP}/targets/maturity", data={"maturity": "5"})
        state = StoreReader(
            records=records, blobs=MemoryBlobStore(), project_id=PROJECT_ID
        ).project()
        assert state.proposal is not None
        assert state.proposal.move is MaturityMove.PROMOTE


class TestCycles:
    def test_the_listing_shows_both_cycles(self, client: FlaskClient) -> None:
        """The page reads the status index, one status at a time."""
        body = page(client, f"{PP}/cycles/")
        assert CYCLE_ID in body
        assert OLD_CYCLE_ID in body

    def test_a_status_filter_narrows_the_listing(self, client: FlaskClient) -> None:
        """The status values come from the enum, so no page lists a status that cannot be."""
        body = page(client, f"{PP}/cycles/", status="failed")
        assert OLD_CYCLE_ID in body
        assert CYCLE_ID not in body

    def test_a_status_the_enum_does_not_hold_is_ignored(self, client: FlaskClient) -> None:
        """A hand edited query string must not 500 a page."""
        assert CYCLE_ID in page(client, f"{PP}/cycles/", status="nonsense")

    def test_a_detail_page_shows_the_four_stages(self, client: FlaskClient) -> None:
        """A person reads what each stage did before reading what it cost."""
        body = page(client, f"{PP}/cycles/{CYCLE_ID}")
        for stage in ("improve", "plan", "act", "observe"):
            assert stage in body

    def test_a_detail_page_shows_both_scorecards(self, client: FlaskClient) -> None:
        """Observe records under its own cycle id, so the two never collide."""
        body = page(client, f"{PP}/cycles/{CYCLE_ID}")
        assert "Improve" in body
        assert "Observe" in body

    def test_a_detail_page_shows_the_plan(self, client: FlaskClient) -> None:
        """A plan step names the targets it advances."""
        body = page(client, f"{PP}/cycles/{CYCLE_ID}")
        assert "step-1" in body
        assert "step-2" in body

    def test_a_detail_page_links_the_pull_request(self, client: FlaskClient) -> None:
        """A human review is the last gate, so the link belongs on the page."""
        assert "https://example.invalid/pull/7" in page(client, f"{PP}/cycles/{CYCLE_ID}")

    def test_a_cycle_with_no_plan_still_renders(self, client: FlaskClient) -> None:
        """The failed cycle never reached the Plan stage."""
        assert page(client, f"{PP}/cycles/{OLD_CYCLE_ID}") != ""

    def test_an_unknown_cycle_renders_the_error_page(self, client: FlaskClient) -> None:
        """A typed cycle id is easy to get wrong."""
        assert client.get(f"{PP}/cycles/nope").status_code == 404


class TestTheStageTokenColumn:
    """The stages pane is where a person learns a ceiling stopped the run.

    ``WrapUpAtLimits`` makes a limited Act run return normally. No ``stopped`` event lands,
    the stage reads ``failed`` because plan steps failed, and the error text names the
    steps rather than the ceiling. So the page has to derive it and say so.
    """

    @staticmethod
    def limited(records: MemoryRecordStore) -> None:
        """Make the Act stage of the seeded cycle read as out of tokens.

        :param records: The record store.
        """
        stages = make_stages()
        stages[2] = stages[2].model_copy(
            update={
                "status": StageStatus.FAILED,
                "token_limit": 1_966_505,
                "usage": Usage(input_tokens=1_952_359),
                "error": "steps 3 to 5 failed",
            }
        )
        put_cycle(records, make_cycle(status=CycleStatus.FAILED, stages=stages))

    def test_a_stage_shows_what_it_used(self, client: FlaskClient) -> None:
        """The seeded stages each used 1200 tokens."""
        assert "1200" in page(client, f"{PP}/cycles/{CYCLE_ID}")

    def test_a_stage_with_no_allowance_shows_no_share(self, client: FlaskClient) -> None:
        """An old record carries no allowance, and a zero share would read as a real one."""
        assert "% of" not in page(client, f"{PP}/cycles/{CYCLE_ID}")

    def test_a_limited_stage_carries_the_badge(
        self,
        client: FlaskClient,
        records: MemoryRecordStore,
    ) -> None:
        self.limited(records)
        assert "token limit" in page(client, f"{PP}/cycles/{CYCLE_ID}")

    def test_a_limited_stage_shows_its_share(
        self,
        client: FlaskClient,
        records: MemoryRecordStore,
    ) -> None:
        """99% of 1966505 says more than the raw count does."""
        body = page(client, f"{PP}/cycles/{CYCLE_ID}")
        self.limited(records)
        assert "% of 1966505" in page(client, f"{PP}/cycles/{CYCLE_ID}")
        assert "% of 1966505" not in body

    def test_a_limited_cycle_explains_itself(
        self,
        client: FlaskClient,
        records: MemoryRecordStore,
    ) -> None:
        """The badge alone does not tell a reader that a retry needs a bigger ceiling."""
        self.limited(records)
        assert "used its whole token allowance" in page(client, f"{PP}/cycles/{CYCLE_ID}")

    def test_a_cycle_inside_its_ceiling_explains_nothing(
        self,
        client: FlaskClient,
        records: MemoryRecordStore,
    ) -> None:
        """A banner on every page would stop meaning anything."""
        stages = [record.model_copy(update={"token_limit": 1_000_000}) for record in make_stages()]
        put_cycle(records, make_cycle(stages=stages))
        body = page(client, f"{PP}/cycles/{CYCLE_ID}")
        assert "token limit" not in body
        assert "used its whole token allowance" not in body


class TestTheStageTranscriptPage:
    """What a stage did, call by call.

    A stage summary says one Act run made 33 tool calls and failed two steps. It cannot say
    which command ran, what came back, or which call the sandbox refused. One observed run
    needed a hand replay to answer that, so the account belongs on a page.
    """

    @staticmethod
    def act(blobs: MemoryBlobStore) -> str:
        """Write an Act transcript over the Act stage of the seeded cycle.

        :param blobs: The blob store.
        :returns: The path of the stage transcript page.
        """
        put_act_transcript(blobs, make_stages()[2].blob_keys["transcript"])
        return f"{PP}/cycles/{CYCLE_ID}/stages/2/transcript"

    def test_the_stages_table_links_the_transcript(self, client: FlaskClient) -> None:
        """The link is the whole feature. A label that is only text helps nobody."""
        assert f"{PP}/cycles/{CYCLE_ID}/stages/2/transcript" in page(
            client, f"{PP}/cycles/{CYCLE_ID}"
        )

    def test_the_page_renders_every_event(
        self,
        client: FlaskClient,
        blobs: MemoryBlobStore,
    ) -> None:
        body = page(client, self.act(blobs))
        for kind in ("brief", "attempts", "tools", "stopped"):
            assert kind in body

    def test_the_page_names_every_tool_call(
        self,
        client: FlaskClient,
        blobs: MemoryBlobStore,
    ) -> None:
        body = page(client, self.act(blobs))
        assert "read_file" in body
        assert "write_file" in body

    def test_a_refused_call_says_so(
        self,
        client: FlaskClient,
        blobs: MemoryBlobStore,
    ) -> None:
        """A refusal reads as an ordinary result otherwise, and it is not one."""
        body = page(client, self.act(blobs))
        assert "refused" in body
        assert "the operator &amp;&amp; is not allowed" in body

    def test_a_call_with_no_answer_says_so(
        self,
        client: FlaskClient,
        blobs: MemoryBlobStore,
    ) -> None:
        """The run ended before that call returned, and a blank result hides it."""
        assert "no answer" in page(client, self.act(blobs))

    def test_a_missing_result_prints_no_none(
        self,
        client: FlaskClient,
        blobs: MemoryBlobStore,
    ) -> None:
        """A details element reading None is noise, so an absent value renders nothing."""
        assert ">None<" not in page(client, self.act(blobs))

    def test_the_page_carries_the_object_key(
        self,
        client: FlaskClient,
        blobs: MemoryBlobStore,
    ) -> None:
        """A person reading a failure may want the file itself."""
        assert "transcripts/" in page(client, self.act(blobs))

    def test_a_council_transcript_renders_on_the_same_page(self, client: FlaskClient) -> None:
        """Improve stores one transcript per target, and the seeded stages point at one."""
        assert "ballot" in page(client, f"{PP}/cycles/{CYCLE_ID}/stages/0/transcript")

    def test_a_label_names_which_transcript(self, client: FlaskClient) -> None:
        """Improve holds a transcript per target, so the label is not optional there."""
        assert page(client, f"{PP}/cycles/{CYCLE_ID}/stages/0/transcript", label="transcript") != ""

    def test_an_unknown_cycle_is_a_404(self, client: FlaskClient) -> None:
        assert client.get(f"{PP}/cycles/nope/stages/0/transcript").status_code == 404

    def test_a_stage_the_cycle_does_not_hold_is_a_404(self, client: FlaskClient) -> None:
        """The seeded cycle ran four stages."""
        assert client.get(f"{PP}/cycles/{CYCLE_ID}/stages/9/transcript").status_code == 404

    def test_a_label_the_stage_does_not_hold_is_a_404(self, client: FlaskClient) -> None:
        assert (
            client.get(
                f"{PP}/cycles/{CYCLE_ID}/stages/0/transcript",
                query_string={"label": "transcript:nope"},
            ).status_code
            == 404
        )

    def test_a_label_that_is_not_a_transcript_is_a_404(
        self,
        client: FlaskClient,
        records: MemoryRecordStore,
    ) -> None:
        """The route refuses it.

        A plan and a diff are not JSON Lines. Reading one here would report no events rather
        than say the page cannot read it.
        """
        stages = make_stages()
        stages[1] = stages[1].model_copy(
            update={"blob_keys": {**stages[1].blob_keys, "plan": "plans/cy-2.json"}}
        )
        put_cycle(records, make_cycle(stages=stages))
        body = page(client, f"{PP}/cycles/{CYCLE_ID}")
        assert "plans/cy-2.json" not in body
        assert (
            client.get(
                f"{PP}/cycles/{CYCLE_ID}/stages/1/transcript",
                query_string={"label": "plan"},
            ).status_code
            == 404
        )

    def test_a_stage_that_wrote_nothing_renders_an_explanation(
        self,
        client: FlaskClient,
        blobs: MemoryBlobStore,
    ) -> None:
        """A dry run and a stage that raised early both read this way."""
        blobs.put_text(make_stages()[2].blob_keys["transcript"], "")
        body = page(client, f"{PP}/cycles/{CYCLE_ID}/stages/2/transcript")
        assert "holds nothing at this key" in body


class TestCouncils:
    def test_the_detail_page_shows_both_rounds(self, client: FlaskClient) -> None:
        """Round one is the honest signal, and the final round shows what talk moved."""
        body = page(client, f"{PP}/councils/{COUNCIL_ID}")
        assert "Round 1" in body
        assert "Round 2" in body

    def test_the_page_shows_the_control_member(self, client: FlaskClient) -> None:
        """Its final ballot is what the discussion was worth."""
        assert "m-3" in page(client, f"{PP}/councils/{COUNCIL_ID}")

    def test_the_page_shows_the_shape_that_ran(self, client: FlaskClient) -> None:
        """The shape is the experiment, so it belongs beside the result."""
        assert "default" in page(client, f"{PP}/councils/{COUNCIL_ID}")

    def test_the_page_shows_the_transcript(self, client: FlaskClient) -> None:
        """A reviewer reads the discussion, not only the verdict."""
        body = page(client, f"{PP}/councils/{COUNCIL_ID}")
        assert "nomination" in body
        assert "dissent" in body

    def test_the_fragment_renders_alone(self, client: FlaskClient) -> None:
        """The page swaps this fragment in, so it must not carry a page frame."""
        body = page(client, f"{PP}/councils/{COUNCIL_ID}/transcript")
        assert "<!doctype html>" not in body
        assert "nomination" in body

    def test_the_fragment_keeps_polling_itself(self, client: FlaskClient) -> None:
        """A swapped fragment that drops the poll attribute stops updating."""
        assert "hx-get" in page(client, f"{PP}/councils/{COUNCIL_ID}/transcript")

    def test_a_standalone_council_renders(self, client: FlaskClient) -> None:
        """A standalone run belongs to no cycle, and it collected no ballot."""
        assert page(client, f"{PP}/councils/{STANDALONE_COUNCIL_ID}") != ""

    @pytest.mark.parametrize("path", [f"{PP}/councils/nope", f"{PP}/councils/nope/transcript"])
    def test_an_unknown_council_is_a_404(self, client: FlaskClient, path: str) -> None:
        """The page and the fragment answer the same way."""
        assert client.get(path).status_code == 404


class TestWork:
    def test_the_listing_shows_the_issue_and_its_lease(self, client: FlaskClient) -> None:
        """A stuck item is almost always a lease that has not lapsed yet."""
        body = page(client, f"{PP}/work/")
        assert ISSUE_KEY in body
        assert "worker-1" in body

    def test_a_status_filter_narrows_the_listing(self, client: FlaskClient) -> None:
        """The seeded item is running, so the queued listing holds nothing."""
        assert ISSUE_KEY not in page(client, f"{PP}/work/", status="queued")

    def test_the_detail_page_shows_the_questions_and_the_cycles(
        self,
        client: FlaskClient,
    ) -> None:
        """A reader follows an issue to the cycle that worked it."""
        body = page(client, f"{PP}/work/{ISSUE_KEY}")
        assert CYCLE_ID in body
        assert OPEN_QUESTION_ID in body

    def test_untrusted_text_renders_escaped(
        self,
        records: MemoryRecordStore,
        blobs: MemoryBlobStore,
        registry: TargetRegistry,
        no_config_file: Any,
    ) -> None:
        """Anyone who can comment on an issue can write into a summary."""
        seed(records, blobs)
        put_work(
            records,
            make_work_item().model_copy(update={"summary": "<script>alert(1)</script>"}),
        )
        body = make_app(records, blobs, registry).test_client().get(f"{PP}/work/").text
        assert "<script>alert(1)</script>" not in body
        assert "&lt;script&gt;" in body

    def test_an_unknown_issue_is_a_404(self, client: FlaskClient) -> None:
        """Jira holds the issue. This store holds only what the loop claimed."""
        assert client.get(f"{PP}/work/SOD-999").status_code == 404

    def test_the_newest_cycle_sits_at_the_top(
        self,
        records: MemoryRecordStore,
        blobs: MemoryBlobStore,
        registry: TargetRegistry,
        no_config_file: Any,
    ) -> None:
        """An issue that failed several times buries its last run otherwise.

        ``cycle_ids`` grows by append, so the stored order reads oldest first. The last run
        is the one a person opens this page to read, so the page reverses it.
        """
        seed(records, blobs)
        put_work(
            records,
            make_work_item().model_copy(
                update={"cycle_ids": ["cy-oldest", "cy-middle", "cy-newest"]}
            ),
        )
        body = make_app(records, blobs, registry).test_client().get(f"{PP}/work/{ISSUE_KEY}").text
        positions = [body.index(f"cy-{name}") for name in ("newest", "middle", "oldest")]
        assert positions == sorted(positions)

    def test_the_newest_cycle_carries_a_marker(
        self,
        records: MemoryRecordStore,
        blobs: MemoryBlobStore,
        registry: TargetRegistry,
        no_config_file: Any,
    ) -> None:
        """A cycle id names its own start time, and nobody reads a timestamp at a glance."""
        seed(records, blobs)
        put_work(records, make_work_item().model_copy(update={"cycle_ids": ["cy-old", "cy-new"]}))
        body = make_app(records, blobs, registry).test_client().get(f"{PP}/work/{ISSUE_KEY}").text
        assert body.count(">latest<") == 1
        assert body.index("cy-new") < body.index(">latest<") < body.index("cy-old")


class TestWhatAnErrandLeft:
    """The detail page shows the report and the children an errand produced.

    The report is the one text on this page a model wrote rather than a person. It renders
    inside a block for the same reason the description does, so the escaping test here is
    not a duplicate of the one above. It covers different text from a different writer.
    """

    #: The blob key the fixture writes the report under.
    KEY = report_blob_key(ISSUE_KEY, ERRAND_RUN_ID)

    def put_report(self, records: MemoryRecordStore, blobs: MemoryBlobStore, body: str) -> None:
        """Make the seeded issue read as a finished ``sb:report`` errand.

        :param records: The record store.
        :param blobs: The blob store.
        :param body: The markdown the errand wrote.
        """
        blobs.put_text(self.KEY, body)
        put_work(
            records,
            make_work_item().model_copy(update={"labels": ["sb:report"], "report_key": self.KEY}),
        )

    def test_the_report_renders(
        self,
        client: FlaskClient,
        records: MemoryRecordStore,
        blobs: MemoryBlobStore,
    ) -> None:
        self.put_report(records, blobs, "# What the run found\n\nNothing blocks the move.\n")
        body = page(client, f"{PP}/work/{ISSUE_KEY}")
        assert "Nothing blocks the move." in body
        assert self.KEY in body

    def test_the_report_renders_as_text_rather_than_markup(
        self,
        client: FlaskClient,
        records: MemoryRecordStore,
        blobs: MemoryBlobStore,
    ) -> None:
        """A model wrote this, and a model reads whatever the repository holds."""
        self.put_report(records, blobs, "<script>alert(1)</script>")
        body = page(client, f"{PP}/work/{ISSUE_KEY}")
        assert "<script>alert(1)</script>" not in body
        assert "&lt;script&gt;" in body

    def test_an_absent_report_says_so(
        self,
        client: FlaskClient,
        records: MemoryRecordStore,
    ) -> None:
        """The item says the run finished, so the page has to account for the empty read."""
        put_work(records, make_work_item().model_copy(update={"report_key": self.KEY}))
        assert "holds no readable report" in page(client, f"{PP}/work/{ISSUE_KEY}")

    def test_a_cycle_item_shows_no_report_section(self, client: FlaskClient) -> None:
        """The seeded item is cycle work, and a cycle writes no report."""
        assert "<h2>Report</h2>" not in page(client, f"{PP}/work/{ISSUE_KEY}")

    def test_the_filed_children_link_to_their_own_pages(
        self,
        client: FlaskClient,
        records: MemoryRecordStore,
    ) -> None:
        """Each child is ordinary cycle work, so each has a page of its own."""
        put_work(records, make_work_item().model_copy(update={"filed_keys": ["SOD-900"]}))
        assert f"{PP}/work/SOD-900" in page(client, f"{PP}/work/{ISSUE_KEY}")

    def test_the_work_kind_reads_off_the_labels(
        self,
        client: FlaskClient,
        records: MemoryRecordStore,
    ) -> None:
        """A label decides the kind, so the page says which kind the label chose."""
        put_work(records, make_work_item().model_copy(update={"labels": ["sb:ops"]}))
        body = page(client, f"{PP}/work/{ISSUE_KEY}")
        assert "opens no pull request" in body


class TestRequeue:
    """Cover the one button that puts a failed issue back in the queue.

    A failed item is unclaimable, so the worker skips it forever. These tests assert the
    button appears only where it helps, and that the write happens.
    """

    @staticmethod
    def fail(records: MemoryRecordStore) -> None:
        """Make the seeded issue read failed, with no lease.

        :param records: The record store.
        """
        put_work(records, make_work_item(status=WorkItemStatus.FAILED, leased=False))

    def test_a_failed_item_shows_the_button(
        self,
        client: FlaskClient,
        records: MemoryRecordStore,
    ) -> None:
        """A person who reads a failure needs the retry on the same page."""
        self.fail(records)
        assert "Try this issue again" in page(client, f"{PP}/work/{ISSUE_KEY}")

    def test_a_running_item_hides_the_button(self, client: FlaskClient) -> None:
        """The seeded item is running, and a running item belongs to a worker."""
        assert "Try this issue again" not in page(client, f"{PP}/work/{ISSUE_KEY}")

    def test_the_post_queues_the_item(
        self,
        client: FlaskClient,
        records: MemoryRecordStore,
        blobs: MemoryBlobStore,
    ) -> None:
        """The worker claims a queued item on its next poll, which is the whole point."""
        self.fail(records)
        response = client.post(f"{PP}/work/{ISSUE_KEY}/requeue", data={"requeue": "Try again"})
        assert response.status_code == 302
        reader = StoreReader(records=records, blobs=blobs, project_id=PROJECT_ID)
        item = reader.work_item(ISSUE_KEY)
        assert item is not None
        assert item.status is WorkItemStatus.QUEUED

    def test_the_post_redirects_back_to_the_item(
        self,
        client: FlaskClient,
        records: MemoryRecordStore,
    ) -> None:
        """A person stays where they were, and the page then reads queued."""
        self.fail(records)
        response = client.post(f"{PP}/work/{ISSUE_KEY}/requeue", data={"requeue": "Try again"})
        assert response.headers["Location"].endswith(f"{PP}/work/{ISSUE_KEY}")

    def test_it_flashes_what_happens_next(
        self,
        client: FlaskClient,
        records: MemoryRecordStore,
    ) -> None:
        """Nothing visible happens for a minute, so the page has to say why."""
        self.fail(records)
        client.post(f"{PP}/work/{ISSUE_KEY}/requeue", data={"requeue": "Try again"})
        assert "back in the queue" in page(client, f"{PP}/work/{ISSUE_KEY}")

    def test_a_running_item_flashes_the_reason(self, client: FlaskClient) -> None:
        """A stale page still carries the button, so the refusal reaches a person here."""
        client.post(f"{PP}/work/{ISSUE_KEY}/requeue", data={"requeue": "Try again"})
        assert "A requeue needs failed" in page(client, f"{PP}/work/{ISSUE_KEY}")

    def test_an_unknown_issue_flashes_the_reason(self, client: FlaskClient) -> None:
        """A typed URL reaches this route, and a person reads a sentence rather than a 500."""
        response = client.post(f"{PP}/work/SOD-999/requeue", data={"requeue": "Try again"})
        assert response.status_code == 302
        assert "no work item exists" in page(client, f"{PP}/work/")

    def test_a_failed_cycle_carries_the_button_too(
        self,
        client: FlaskClient,
        records: MemoryRecordStore,
    ) -> None:
        """A person who reads a failure reads it on the cycle page, so the retry sits there."""
        put_cycle(records, make_cycle(status=CycleStatus.FAILED))
        assert "Try this issue again" in page(client, f"{PP}/cycles/{CYCLE_ID}")

    def test_a_finished_cycle_hides_the_button(self, client: FlaskClient) -> None:
        """The seeded cycle is done, and a done cycle needs no retry."""
        assert "Try this issue again" not in page(client, f"{PP}/cycles/{CYCLE_ID}")

    def test_a_scheduled_cycle_hides_the_button(
        self,
        client: FlaskClient,
        records: MemoryRecordStore,
    ) -> None:
        """A cycle with no issue has no queue entry to return anything to."""
        failed = make_cycle(status=CycleStatus.FAILED).model_copy(update={"work_item_key": None})
        put_cycle(records, failed)
        assert "Try this issue again" not in page(client, f"{PP}/cycles/{CYCLE_ID}")

    def test_the_cycle_button_queues_the_issue(
        self,
        client: FlaskClient,
        records: MemoryRecordStore,
        blobs: MemoryBlobStore,
    ) -> None:
        """The form posts to the work route, because the queue holds the retry."""
        self.fail(records)
        put_cycle(records, make_cycle(status=CycleStatus.FAILED))
        page(client, f"{PP}/cycles/{CYCLE_ID}")
        client.post(f"{PP}/work/{ISSUE_KEY}/requeue", data={"requeue": "Try again"})
        reader = StoreReader(records=records, blobs=blobs, project_id=PROJECT_ID)
        item = reader.work_item(ISSUE_KEY)
        assert item is not None
        assert item.status is WorkItemStatus.QUEUED


class TestTheStartNowButton:
    """A person says the writing is finished, and the issue stops waiting.

    A new issue waits six hours after Jira created it, because a person writes an issue and
    then keeps editing it. The button drops the wait on one issue. It starts no cycle, and
    the worker claims the issue on its next poll.

    The create time comes from the real clock rather than from ``SEEDED_NOW``. The view
    reads :func:`datetime.datetime.now`, so an item seeded in the past is never held.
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

    def test_a_held_item_shows_the_button(
        self,
        client: FlaskClient,
        records: MemoryRecordStore,
    ) -> None:
        """A person reading a quiet queue needs the override on the same page."""
        self.hold(records)
        assert "Start this issue now" in page(client, f"{PP}/work/{ISSUE_KEY}")

    def test_a_held_item_says_when_the_wait_ends(
        self,
        client: FlaskClient,
        records: MemoryRecordStore,
    ) -> None:
        """Nothing visible happens for six hours, so the page has to say why."""
        self.hold(records)
        assert "held" in page(client, f"{PP}/work/{ISSUE_KEY}")

    def test_a_running_item_hides_the_button(self, client: FlaskClient) -> None:
        """The seeded item is running, and a running item started long ago."""
        assert "Start this issue now" not in page(client, f"{PP}/work/{ISSUE_KEY}")

    def test_the_post_drops_the_wait(
        self,
        client: FlaskClient,
        records: MemoryRecordStore,
        blobs: MemoryBlobStore,
    ) -> None:
        """The worker claims the item on its next poll, which is the whole point."""
        self.hold(records)
        response = client.post(f"{PP}/work/{ISSUE_KEY}/start", data={"start": "Start now"})
        assert response.status_code == 302
        reader = StoreReader(records=records, blobs=blobs, project_id=PROJECT_ID)
        item = reader.work_item(ISSUE_KEY)
        assert item is not None
        assert item.skip_start_delay is True
        assert item.is_held(dt.datetime.now(tz=dt.UTC), 21600) is False

    def test_the_post_redirects_back_to_the_item(
        self,
        client: FlaskClient,
        records: MemoryRecordStore,
    ) -> None:
        """A person stays where they were, and the page then shows no button."""
        self.hold(records)
        response = client.post(f"{PP}/work/{ISSUE_KEY}/start", data={"start": "Start now"})
        assert response.headers["Location"].endswith(f"{PP}/work/{ISSUE_KEY}")

    def test_it_flashes_what_happens_next(
        self,
        client: FlaskClient,
        records: MemoryRecordStore,
    ) -> None:
        """Nothing visible happens for a minute, so the page has to say why."""
        self.hold(records)
        client.post(f"{PP}/work/{ISSUE_KEY}/start", data={"start": "Start now"})
        assert "no longer waits" in page(client, f"{PP}/work/{ISSUE_KEY}")

    def test_a_running_item_flashes_the_reason(self, client: FlaskClient) -> None:
        """A stale page still carries the button, so the refusal reaches a person here."""
        client.post(f"{PP}/work/{ISSUE_KEY}/start", data={"start": "Start now"})
        assert "A start needs queued" in page(client, f"{PP}/work/{ISSUE_KEY}")

    def test_an_unknown_issue_flashes_the_reason(self, client: FlaskClient) -> None:
        """A typed URL reaches this route, and a person reads a sentence rather than a 500."""
        response = client.post(f"{PP}/work/SOD-999/start", data={"start": "Start now"})
        assert response.status_code == 302
        assert "no work item exists" in page(client, f"{PP}/work/")

    def test_the_list_page_names_the_held_state(
        self,
        client: FlaskClient,
        records: MemoryRecordStore,
    ) -> None:
        """An operator reading a quiet queue needs the difference between held and empty."""
        self.hold(records)
        assert "held" in page(client, f"{PP}/work/")


class TestTheReleaseWaitButton:
    """A person lets one waiting issue run once, and the label stays on the issue.

    The start delay button and this one look alike and differ on one point. A waived delay
    never needs waiving again. A label does not run out, so this release covers one run.
    """

    @staticmethod
    def wait(records: MemoryRecordStore) -> None:
        """Make the seeded issue read queued, carrying the ``sb:wait`` label.

        :param records: The record store.
        """
        put_work(
            records,
            make_work_item(status=WorkItemStatus.QUEUED, leased=False).model_copy(
                update={"labels": ["security", WAIT_LABEL]}
            ),
        )

    def test_a_waiting_item_shows_the_button(
        self,
        client: FlaskClient,
        records: MemoryRecordStore,
    ) -> None:
        """A person reading a queued item that never runs needs the override on that page."""
        self.wait(records)
        assert "Run this issue once" in page(client, f"{PP}/work/{ISSUE_KEY}")

    def test_a_waiting_item_says_what_holds_it(
        self,
        client: FlaskClient,
        records: MemoryRecordStore,
    ) -> None:
        """Nothing ever happens to a waiting item, so the page has to say why."""
        self.wait(records)
        assert "sb:wait" in page(client, f"{PP}/work/{ISSUE_KEY}")

    def test_an_unlabelled_item_hides_the_button(self, client: FlaskClient) -> None:
        """The seeded item carries no wait label, so nothing holds it."""
        assert "Run this issue once" not in page(client, f"{PP}/work/{ISSUE_KEY}")

    def test_the_post_releases_one_run(
        self,
        client: FlaskClient,
        records: MemoryRecordStore,
        blobs: MemoryBlobStore,
    ) -> None:
        """The worker claims the item on its next poll, which is the whole point."""
        self.wait(records)
        response = client.post(f"{PP}/work/{ISSUE_KEY}/release", data={"release": "Run once"})
        assert response.status_code == 302
        reader = StoreReader(records=records, blobs=blobs, project_id=PROJECT_ID)
        item = reader.work_item(ISSUE_KEY)
        assert item is not None
        assert item.skip_wait_label is True
        assert item.is_waiting() is False

    def test_the_post_keeps_the_label(
        self,
        client: FlaskClient,
        records: MemoryRecordStore,
        blobs: MemoryBlobStore,
    ) -> None:
        """No Jira field is written here. Ending the wait for good happens on the board."""
        self.wait(records)
        client.post(f"{PP}/work/{ISSUE_KEY}/release", data={"release": "Run once"})
        reader = StoreReader(records=records, blobs=blobs, project_id=PROJECT_ID)
        item = reader.work_item(ISSUE_KEY)
        assert item is not None
        assert WAIT_LABEL in item.labels

    def test_the_post_redirects_back_to_the_item(
        self,
        client: FlaskClient,
        records: MemoryRecordStore,
    ) -> None:
        """A person stays where they were, and the page then shows no button."""
        self.wait(records)
        response = client.post(f"{PP}/work/{ISSUE_KEY}/release", data={"release": "Run once"})
        assert response.headers["Location"].endswith(f"{PP}/work/{ISSUE_KEY}")

    def test_it_flashes_that_the_wait_returns(
        self,
        client: FlaskClient,
        records: MemoryRecordStore,
    ) -> None:
        """One run, not every run. A person who read this as permanent would be surprised."""
        self.wait(records)
        client.post(f"{PP}/work/{ISSUE_KEY}/release", data={"release": "Run once"})
        assert "waits again" in page(client, f"{PP}/work/{ISSUE_KEY}")

    def test_a_running_item_flashes_the_reason(self, client: FlaskClient) -> None:
        """A stale page still carries the button, so the refusal reaches a person here."""
        put_work(
            MemoryRecordStore(),
            make_work_item(status=WorkItemStatus.RUNNING, leased=True),
        )
        client.post(f"{PP}/work/{ISSUE_KEY}/release", data={"release": "Run once"})
        assert "carries no sb:wait" in page(client, f"{PP}/work/{ISSUE_KEY}")

    def test_an_unknown_issue_flashes_the_reason(self, client: FlaskClient) -> None:
        """A typed URL reaches this route, and a person reads a sentence rather than a 500."""
        response = client.post(f"{PP}/work/SOD-999/release", data={"release": "Run once"})
        assert response.status_code == 302
        assert "no work item exists" in page(client, f"{PP}/work/")

    def test_the_list_page_names_the_waiting_state(
        self,
        client: FlaskClient,
        records: MemoryRecordStore,
    ) -> None:
        """A queued row that never runs reads as a stuck queue without this."""
        self.wait(records)
        assert "sb:wait" in page(client, f"{PP}/work/")


class TestTheSprintFilter:
    """The work page filters on the sprint Jira reports, which a refresh records per poll."""

    @staticmethod
    def in_sprint(records: MemoryRecordStore) -> None:
        """Put the seeded issue in an open sprint.

        :param records: The record store.
        """
        put_work(records, make_work_item().model_copy(update={"in_active_sprint": True}))

    def test_the_page_offers_the_filter(self, client: FlaskClient) -> None:
        assert "active sprint" in page(client, f"{PP}/work/")

    def test_the_filter_keeps_an_item_in_an_open_sprint(
        self,
        client: FlaskClient,
        records: MemoryRecordStore,
    ) -> None:
        self.in_sprint(records)
        assert ISSUE_KEY in page(client, f"{PP}/work/", sprint="1")

    def test_the_filter_drops_an_item_outside_every_sprint(self, client: FlaskClient) -> None:
        """The seeded item sits in no sprint, so the filtered page has to leave it out."""
        assert ISSUE_KEY not in page(client, f"{PP}/work/", sprint="1")

    def test_no_filter_shows_every_item(self, client: FlaskClient) -> None:
        assert ISSUE_KEY in page(client, f"{PP}/work/")

    def test_the_filter_combines_with_the_status(
        self,
        client: FlaskClient,
        records: MemoryRecordStore,
    ) -> None:
        """Two different questions, so changing one must not clear the other."""
        self.in_sprint(records)
        assert ISSUE_KEY in page(client, f"{PP}/work/", status="running", sprint="1")
        assert ISSUE_KEY not in page(client, f"{PP}/work/", status="failed", sprint="1")

    def test_the_status_links_keep_the_sprint_filter(self, client: FlaskClient) -> None:
        assert "status=running&amp;sprint=1" in page(client, f"{PP}/work/", sprint="1")

    def test_the_sprint_link_keeps_the_status(self, client: FlaskClient) -> None:
        found = page(client, f"{PP}/work/", status="running")
        assert "status=running&amp;sprint=1" in found

    def test_a_filter_takes_no_token(self, client: FlaskClient) -> None:
        """Both filters are links rather than a form, so a bookmark works and CSRF applies not."""
        assert client.get(f"{PP}/work/", query_string={"sprint": "1"}).status_code == 200


class TestTheTokenCeilingField:
    """The retry form can raise the cycle token ceiling for one attempt.

    A run that reached the ceiling stops mid plan. A retry under the same ceiling reaches
    the same place, so the retry needs this field to be worth pressing.
    """

    @staticmethod
    def fail(records: MemoryRecordStore) -> None:
        """Make the seeded issue read failed, with no lease.

        :param records: The record store.
        """
        put_work(records, make_work_item(status=WorkItemStatus.FAILED, leased=False))

    def test_the_failed_item_page_offers_the_field(
        self,
        client: FlaskClient,
        records: MemoryRecordStore,
    ) -> None:
        self.fail(records)
        assert "token_multiplier" in page(client, f"{PP}/work/{ISSUE_KEY}")

    def test_the_failed_cycle_page_offers_it_too(
        self,
        client: FlaskClient,
        records: MemoryRecordStore,
    ) -> None:
        """Both pages carry the retry form, so a field on one alone would surprise a reader."""
        self.fail(records)
        put_cycle(records, make_cycle(status=CycleStatus.FAILED))
        assert "token_multiplier" in page(client, f"{PP}/cycles/{CYCLE_ID}")

    def test_every_offered_choice_renders(
        self,
        client: FlaskClient,
        records: MemoryRecordStore,
    ) -> None:
        self.fail(records)
        body = page(client, f"{PP}/work/{ISSUE_KEY}")
        for _value, label in TOKEN_MULTIPLIERS:
            assert label in body

    def test_a_post_with_no_choice_still_queues_the_item(
        self,
        client: FlaskClient,
        records: MemoryRecordStore,
        blobs: MemoryBlobStore,
    ) -> None:
        """An API style post carries no select value, and the default has to cover it."""
        self.fail(records)
        client.post(f"{PP}/work/{ISSUE_KEY}/requeue", data={"requeue": "Try again"})
        reader = StoreReader(records=records, blobs=blobs, project_id=PROJECT_ID)
        item = reader.work_item(ISSUE_KEY)
        assert item is not None
        assert item.token_multiplier is None

    def test_a_chosen_multiplier_reaches_the_item(
        self,
        client: FlaskClient,
        records: MemoryRecordStore,
        blobs: MemoryBlobStore,
    ) -> None:
        self.fail(records)
        client.post(
            f"{PP}/work/{ISSUE_KEY}/requeue",
            data={"requeue": "Try again", "token_multiplier": "2.0"},
        )
        reader = StoreReader(records=records, blobs=blobs, project_id=PROJECT_ID)
        item = reader.work_item(ISSUE_KEY)
        assert item is not None
        assert item.token_multiplier == 2.0

    def test_the_flash_names_the_raise(
        self,
        client: FlaskClient,
        records: MemoryRecordStore,
    ) -> None:
        """A person who picked a raise needs to read that it took."""
        self.fail(records)
        client.post(
            f"{PP}/work/{ISSUE_KEY}/requeue",
            data={"requeue": "Try again", "token_multiplier": "3.0"},
        )
        assert "3x tokens" in page(client, f"{PP}/work/{ISSUE_KEY}")

    def test_a_plain_retry_flashes_no_raise(
        self,
        client: FlaskClient,
        records: MemoryRecordStore,
    ) -> None:
        self.fail(records)
        client.post(f"{PP}/work/{ISSUE_KEY}/requeue", data={"requeue": "Try again"})
        assert (
            "tokens"
            not in page(client, f"{PP}/work/{ISSUE_KEY}").split("back in the queue")[1][:80]
        )

    def test_a_choice_outside_the_list_is_refused(
        self,
        client: FlaskClient,
        records: MemoryRecordStore,
        blobs: MemoryBlobStore,
    ) -> None:
        """The form validates the choice, so the writer's range check covers the API alone."""
        self.fail(records)
        client.post(
            f"{PP}/work/{ISSUE_KEY}/requeue",
            data={"requeue": "Try again", "token_multiplier": "50"},
        )
        reader = StoreReader(records=records, blobs=blobs, project_id=PROJECT_ID)
        item = reader.work_item(ISSUE_KEY)
        assert item is not None
        assert item.status is WorkItemStatus.FAILED

    def test_a_pending_raise_reads_on_the_item_page(
        self,
        client: FlaskClient,
        records: MemoryRecordStore,
    ) -> None:
        """A second person must see that the next cycle already carries a raised ceiling."""
        put_work(records, make_work_item().model_copy(update={"token_multiplier": 2.0}))
        assert "2x" in page(client, f"{PP}/work/{ISSUE_KEY}")

    def test_an_item_with_no_raise_says_so(self, client: FlaskClient) -> None:
        assert "as configured" in page(client, f"{PP}/work/{ISSUE_KEY}")


class TestTheOriginRefreshField:
    """The retry form can start the next cycle from the commit origin holds.

    A person who fixed the branch by hand and pushed gets nothing from a plain retry,
    because nothing moves the work branch onto the pushed commit.
    """

    @staticmethod
    def fail(records: MemoryRecordStore) -> None:
        """Make the seeded issue read failed, with no lease.

        :param records: The record store.
        """
        put_work(records, make_work_item(status=WorkItemStatus.FAILED, leased=False))

    def test_the_failed_item_page_offers_the_box(
        self,
        client: FlaskClient,
        records: MemoryRecordStore,
    ) -> None:
        self.fail(records)
        assert "refresh_from_origin" in page(client, f"{PP}/work/{ISSUE_KEY}")

    def test_the_failed_cycle_page_offers_it_too(
        self,
        client: FlaskClient,
        records: MemoryRecordStore,
    ) -> None:
        """Both pages carry the retry form, so a field on one alone would surprise a reader."""
        self.fail(records)
        put_cycle(records, make_cycle(status=CycleStatus.FAILED))
        assert "refresh_from_origin" in page(client, f"{PP}/cycles/{CYCLE_ID}")

    def test_the_page_says_what_the_box_discards(
        self,
        client: FlaskClient,
        records: MemoryRecordStore,
    ) -> None:
        """A person must read the cost before the post, not find it after."""
        self.fail(records)
        assert "discards" in page(client, f"{PP}/work/{ISSUE_KEY}")

    def test_an_unchecked_box_asks_for_nothing(
        self,
        client: FlaskClient,
        records: MemoryRecordStore,
        blobs: MemoryBlobStore,
    ) -> None:
        """An unchecked box sends no value at all, so the default carries this case."""
        self.fail(records)
        client.post(f"{PP}/work/{ISSUE_KEY}/requeue", data={"requeue": "Try again"})
        reader = StoreReader(records=records, blobs=blobs, project_id=PROJECT_ID)
        item = reader.work_item(ISSUE_KEY)
        assert item is not None
        assert item.refresh_from_origin is False

    def test_a_checked_box_reaches_the_item(
        self,
        client: FlaskClient,
        records: MemoryRecordStore,
        blobs: MemoryBlobStore,
    ) -> None:
        self.fail(records)
        client.post(
            f"{PP}/work/{ISSUE_KEY}/requeue",
            data={"requeue": "Try again", "refresh_from_origin": "y"},
        )
        reader = StoreReader(records=records, blobs=blobs, project_id=PROJECT_ID)
        item = reader.work_item(ISSUE_KEY)
        assert item is not None
        assert item.refresh_from_origin is True

    def test_the_flash_names_the_refresh(
        self,
        client: FlaskClient,
        records: MemoryRecordStore,
    ) -> None:
        """Discarding work is a decision, so the message confirms it took."""
        self.fail(records)
        client.post(
            f"{PP}/work/{ISSUE_KEY}/requeue",
            data={"requeue": "Try again", "refresh_from_origin": "y"},
        )
        assert "starts from the commit origin holds" in page(client, f"{PP}/work/{ISSUE_KEY}")

    def test_a_plain_retry_flashes_no_refresh(
        self,
        client: FlaskClient,
        records: MemoryRecordStore,
    ) -> None:
        self.fail(records)
        client.post(f"{PP}/work/{ISSUE_KEY}/requeue", data={"requeue": "Try again"})
        assert "starts from the commit origin holds" not in page(client, f"{PP}/work/{ISSUE_KEY}")

    def test_a_pending_refresh_reads_on_the_item_page(
        self,
        client: FlaskClient,
        records: MemoryRecordStore,
    ) -> None:
        """A second person must see that the next cycle already discards the worktree."""
        put_work(records, make_work_item().model_copy(update={"refresh_from_origin": True}))
        assert "asked for" in page(client, f"{PP}/work/{ISSUE_KEY}")

    def test_an_item_with_no_refresh_says_so(self, client: FlaskClient) -> None:
        assert "none asked for" in page(client, f"{PP}/work/{ISSUE_KEY}")


class TestTheCommitDiscardBox:
    """The second retry box. It throws the branch away rather than moving it forward.

    A reader has to be able to tell the two apart before the post. So the page says what
    each one does, and sodbreak refuses the pair rather than guessing.
    """

    def fail(self, records: MemoryRecordStore) -> None:
        """Put one failed item in the store, so the retry form renders.

        :param records: The record store.
        """
        put_work(records, make_work_item(status=WorkItemStatus.FAILED, leased=False))

    def test_the_failed_item_page_offers_the_box(
        self,
        client: FlaskClient,
        records: MemoryRecordStore,
    ) -> None:
        self.fail(records)
        assert "discard_commits" in page(client, f"{PP}/work/{ISSUE_KEY}")

    def test_the_failed_cycle_page_offers_it_too(
        self,
        client: FlaskClient,
        records: MemoryRecordStore,
    ) -> None:
        self.fail(records)
        put_cycle(records, make_cycle(status=CycleStatus.FAILED))
        assert "discard_commits" in page(client, f"{PP}/cycles/{CYCLE_ID}")

    def test_the_page_warns_that_the_push_forces(
        self,
        client: FlaskClient,
        records: MemoryRecordStore,
    ) -> None:
        """A force is a boundary rather than a detail, so a person reads it first."""
        self.fail(records)
        assert "push then forces" in page(client, f"{PP}/work/{ISSUE_KEY}")

    def test_an_unchecked_box_asks_for_nothing(
        self,
        client: FlaskClient,
        records: MemoryRecordStore,
        blobs: MemoryBlobStore,
    ) -> None:
        self.fail(records)
        client.post(f"{PP}/work/{ISSUE_KEY}/requeue", data={"requeue": "Try again"})
        reader = StoreReader(records=records, blobs=blobs, project_id=PROJECT_ID)
        item = reader.work_item(ISSUE_KEY)
        assert item is not None
        assert item.discard_commits is False

    def test_a_checked_box_reaches_the_item(
        self,
        client: FlaskClient,
        records: MemoryRecordStore,
        blobs: MemoryBlobStore,
    ) -> None:
        self.fail(records)
        client.post(
            f"{PP}/work/{ISSUE_KEY}/requeue",
            data={"requeue": "Try again", "discard_commits": "y"},
        )
        reader = StoreReader(records=records, blobs=blobs, project_id=PROJECT_ID)
        item = reader.work_item(ISSUE_KEY)
        assert item is not None
        assert item.discard_commits is True

    def test_the_flash_names_the_discard(
        self,
        client: FlaskClient,
        records: MemoryRecordStore,
    ) -> None:
        self.fail(records)
        client.post(
            f"{PP}/work/{ISSUE_KEY}/requeue",
            data={"requeue": "Try again", "discard_commits": "y"},
        )
        assert "discards every commit on the branch" in page(client, f"{PP}/work/{ISSUE_KEY}")

    def test_both_boxes_together_are_refused(
        self,
        client: FlaskClient,
        records: MemoryRecordStore,
    ) -> None:
        self.fail(records)
        client.post(
            f"{PP}/work/{ISSUE_KEY}/requeue",
            data={"requeue": "Try again", "refresh_from_origin": "y", "discard_commits": "y"},
        )
        assert "Pick one" in page(client, f"{PP}/work/{ISSUE_KEY}")

    def test_a_refused_pair_writes_nothing(
        self,
        client: FlaskClient,
        records: MemoryRecordStore,
        blobs: MemoryBlobStore,
    ) -> None:
        """A refusal that half applied would be worse than either box on its own."""
        self.fail(records)
        client.post(
            f"{PP}/work/{ISSUE_KEY}/requeue",
            data={"requeue": "Try again", "refresh_from_origin": "y", "discard_commits": "y"},
        )
        reader = StoreReader(records=records, blobs=blobs, project_id=PROJECT_ID)
        item = reader.work_item(ISSUE_KEY)
        assert item is not None
        assert item.status is WorkItemStatus.FAILED
        assert item.discard_commits is False
        assert item.refresh_from_origin is False

    def test_a_pending_discard_reads_on_the_item_page(
        self,
        client: FlaskClient,
        records: MemoryRecordStore,
    ) -> None:
        """A second person must see that the next cycle already throws the branch away."""
        put_work(records, make_work_item().model_copy(update={"discard_commits": True}))
        assert "resets this branch onto the default branch" in page(
            client, f"{PP}/work/{ISSUE_KEY}"
        )


class TestAnotherTurn:
    """Cover the form that asks one cycle for another Act turn.

    The form writes a record and returns. The worker runs the turn, so these tests assert
    what a person sees and what lands in the store, never that an agent ran.
    """

    @staticmethod
    def with_conversation(records: MemoryRecordStore) -> None:
        """Make the seeded cycle carry a saved Act conversation.

        The form appears only when one exists, because a turn with nothing to continue would
        start Act from zero.

        :param records: The record store.
        """
        stages = make_stages()
        stages[2] = stages[2].model_copy(update={"conversation_id": "conv-1"})
        put_cycle(records, make_cycle(stages=stages))

    def test_a_saved_conversation_shows_the_form(
        self,
        client: FlaskClient,
        records: MemoryRecordStore,
    ) -> None:
        self.with_conversation(records)
        body = page(client, f"{PP}/cycles/{CYCLE_ID}")
        assert 'name="kind"' in body
        assert 'name="message"' in body

    def test_a_cycle_with_an_issue_shows_the_form_without_a_conversation(
        self, client: FlaskClient
    ) -> None:
        """An errand ask runs over the issue and needs no saved conversation."""
        body = page(client, f"{PP}/cycles/{CYCLE_ID}")
        assert 'name="kind"' in body
        assert "there is nothing to continue" not in body

    def test_a_cycle_with_neither_says_so(
        self, client: FlaskClient, records: MemoryRecordStore
    ) -> None:
        """No conversation and no issue leaves nothing to continue and nothing to run against."""
        put_cycle(records, make_cycle().model_copy(update={"work_item_key": None}))
        body = page(client, f"{PP}/cycles/{CYCLE_ID}")
        assert "there is nothing to continue" in body
        assert 'name="kind"' not in body

    def test_the_post_queues_the_turn(
        self,
        client: FlaskClient,
        records: MemoryRecordStore,
    ) -> None:
        """The worker claims it on its next poll, which is the whole point of the record."""
        self.with_conversation(records)
        response = client.post(
            f"{PP}/cycles/{CYCLE_ID}/say",
            data={"message": "fix the lint error", "say": "Run another turn"},
        )
        assert response.status_code == 302
        assert ContinuationQueue(records=records).waiting_for(CYCLE_ID) is not None

    def test_the_post_redirects_back_to_the_cycle(
        self,
        client: FlaskClient,
        records: MemoryRecordStore,
    ) -> None:
        self.with_conversation(records)
        response = client.post(
            f"{PP}/cycles/{CYCLE_ID}/say",
            data={"message": "fix the lint error", "say": "Run another turn"},
        )
        assert response.headers["Location"].endswith(f"{PP}/cycles/{CYCLE_ID}")

    def test_it_flashes_what_happens_next(
        self,
        client: FlaskClient,
        records: MemoryRecordStore,
    ) -> None:
        """Nothing visible happens for minutes, so the page has to say why."""
        self.with_conversation(records)
        client.post(
            f"{PP}/cycles/{CYCLE_ID}/say",
            data={"message": "fix the lint error", "say": "Run another turn"},
        )
        assert "the turn ask is queued" in page(client, f"{PP}/cycles/{CYCLE_ID}")

    def test_the_message_reads_on_the_page(
        self,
        client: FlaskClient,
        records: MemoryRecordStore,
    ) -> None:
        """A person needs to read back what they asked for."""
        self.with_conversation(records)
        client.post(
            f"{PP}/cycles/{CYCLE_ID}/say",
            data={"message": "fix the lint error", "say": "Run another turn"},
        )
        assert "fix the lint error" in page(client, f"{PP}/cycles/{CYCLE_ID}")

    def test_an_empty_message_is_refused(
        self,
        client: FlaskClient,
        records: MemoryRecordStore,
    ) -> None:
        """The form validator catches this one, so the writer never sees it."""
        self.with_conversation(records)
        client.post(f"{PP}/cycles/{CYCLE_ID}/say", data={"message": "", "say": "Run another turn"})
        assert "that message is empty or too long" in page(client, f"{PP}/cycles/{CYCLE_ID}")

    def test_a_long_message_is_refused(
        self,
        client: FlaskClient,
        records: MemoryRecordStore,
    ) -> None:
        """The form and the writer refuse the same length, so this never reaches the store."""
        self.with_conversation(records)
        client.post(
            f"{PP}/cycles/{CYCLE_ID}/say",
            data={"message": "x" * (MAX_MESSAGE + 1), "say": "Run another turn"},
        )
        assert ContinuationQueue(records=records).waiting_for(CYCLE_ID) is None

    def test_a_second_ask_flashes_the_reason(
        self,
        client: FlaskClient,
        records: MemoryRecordStore,
    ) -> None:
        """One cycle holds one waiting turn, and a stale page still carries the form."""
        self.with_conversation(records)
        data = {"message": "fix the lint error", "say": "Run another turn"}
        client.post(f"{PP}/cycles/{CYCLE_ID}/say", data=data)
        client.post(f"{PP}/cycles/{CYCLE_ID}/say", data={**data, "message": "and the test too"})
        assert "an ask already waits" in page(client, f"{PP}/cycles/{CYCLE_ID}")

    def test_an_unknown_cycle_reads_404(self, client: FlaskClient) -> None:
        """A redirect would land on a 404 page, so a flashed sentence would never be read."""
        response = client.post(
            f"{PP}/cycles/cy-404/say",
            data={"message": "fix the lint error", "say": "Run another turn"},
        )
        assert response.status_code == 404

    def test_the_empty_panel_says_so(self, client: FlaskClient) -> None:
        """An empty table with no sentence reads like a broken page."""
        assert "Nobody has asked this cycle" in page(client, f"{PP}/cycles/{CYCLE_ID}/turns")

    def test_the_panel_polls_while_a_turn_waits(
        self,
        client: FlaskClient,
        records: MemoryRecordStore,
    ) -> None:
        """A queued turn changes without a page load, so the fragment has to refresh itself."""
        self.with_conversation(records)
        ContinuationQueue(records=records).ask(CYCLE_ID, "fix the lint error")
        assert "hx-trigger" in page(client, f"{PP}/cycles/{CYCLE_ID}/turns")

    def test_the_panel_stops_polling_once_the_turn_ran(
        self,
        client: FlaskClient,
        records: MemoryRecordStore,
    ) -> None:
        """A page left open on an old cycle must cost the web process nothing."""
        self.with_conversation(records)
        queue = ContinuationQueue(records=records)
        queue.ask(CYCLE_ID, "fix the lint error")
        claimed = queue.claim()
        assert claimed is not None
        queue.finish(claimed, turn=1)
        assert "hx-trigger" not in page(client, f"{PP}/cycles/{CYCLE_ID}/turns")

    def test_the_panel_refuses_an_unknown_cycle(self, client: FlaskClient) -> None:
        """A poll against a deleted cycle reads 404 rather than an empty table."""
        assert client.get(f"{PP}/cycles/cy-404/turns").status_code == 404


class TestQuestions:
    def test_the_listing_opens_on_the_open_questions(self, client: FlaskClient) -> None:
        """Those are the ones that hold a cycle."""
        body = page(client, f"{PP}/questions/")
        assert OPEN_QUESTION_ID in body
        assert ANSWERED_QUESTION_ID not in body

    def test_a_status_filter_finds_the_answered_question(self, client: FlaskClient) -> None:
        """A reader checks what was already decided."""
        assert ANSWERED_QUESTION_ID in page(client, f"{PP}/questions/", status="answered")

    def test_an_approval_question_renders_its_options(self, client: FlaskClient) -> None:
        """An approval gate asks a closed question."""
        body = page(client, f"{PP}/questions/{ISSUE_KEY}/{OPEN_QUESTION_ID}")
        assert "<option" in body

    def test_an_answered_question_renders_its_answer(self, client: FlaskClient) -> None:
        """An answer releases a blocked cycle, so it is worth attributing."""
        body = page(client, f"{PP}/questions/{ISSUE_KEY}/{ANSWERED_QUESTION_ID}")
        assert "Push it." in body
        assert "a person" in body

    def test_an_unknown_question_is_a_404(self, client: FlaskClient) -> None:
        """The id comes from the loop, so a typed one is easy to get wrong."""
        assert client.get(f"{PP}/questions/{ISSUE_KEY}/nope").status_code == 404


class TestAnswerAQuestion:
    def _answer(self, client: FlaskClient, text: str, question_id: str) -> Any:
        """Post one answer.

        :param client: The test client.
        :param text: The answer.
        :param question_id: The question id.
        :returns: The response.
        """
        return client.post(
            f"{PP}/questions/{ISSUE_KEY}/{question_id}/answer",
            data={"answer": text},
            follow_redirects=True,
        )

    def test_an_offered_option_is_recorded(
        self,
        client: FlaskClient,
        records: MemoryRecordStore,
    ) -> None:
        """The loop reads the record on its next poll."""
        response = self._answer(client, "yes", OPEN_QUESTION_ID)
        assert "the answer is recorded" in response.text
        reader = StoreReader(records=records, blobs=MemoryBlobStore(), project_id=PROJECT_ID)
        question = reader.question(ISSUE_KEY, OPEN_QUESTION_ID)
        assert question is not None
        assert question.status is QuestionStatus.ANSWERED
        assert question.answer == "yes"

    def test_an_answer_outside_the_options_is_refused(self, client: FlaskClient) -> None:
        """The option check sits in the channel, so a hand built post fails closed too."""
        response = self._answer(client, "maybe", OPEN_QUESTION_ID)
        assert "was refused" in response.text

    def test_a_second_answer_is_refused(self, client: FlaskClient) -> None:
        """The first answer may already have changed what the loop did."""
        response = self._answer(client, "Push it again.", ANSWERED_QUESTION_ID)
        assert "was refused" in response.text

    def test_an_empty_answer_is_refused(self, client: FlaskClient) -> None:
        """The form validator catches this one before the channel sees it."""
        response = self._answer(client, "", OPEN_QUESTION_ID)
        assert "did not arrive" in response.text

    def test_an_answer_to_an_unknown_question_is_refused(self, client: FlaskClient) -> None:
        """The post route answers rather than 404ing, so the flash says why."""
        response = self._answer(client, "yes", "nope")
        assert "was refused" in response.text

    def test_an_answer_needs_no_jira_credential(
        self,
        records: MemoryRecordStore,
        blobs: MemoryBlobStore,
        registry: TargetRegistry,
        no_config_file: Any,
    ) -> None:
        """A web process with no Jira token still answers. The channel writes the record."""
        seed(records, blobs)
        app = make_app(records, blobs, registry)

        assert feedback_of(app).client is None
        response = app.test_client().post(
            f"{PP}/questions/{ISSUE_KEY}/{OPEN_QUESTION_ID}/answer",
            data={"answer": "no"},
            follow_redirects=True,
        )
        assert "the answer is recorded" in response.text


class TestSettings:
    """Cover the settings page.

    The page reads the resolved configuration and edits none of it. So most of the tests
    assert on what it shows, and one asserts on what it must never show. The queue switch is
    the one write, and :class:`TestTheQueueSwitchOnTheSettingsPage` covers it.
    """

    def test_it_names_every_shipped_backend(self, client: FlaskClient) -> None:
        """A new registry entry has to appear with no edit to the page."""
        from sodbreak.llm.providers import PROVIDERS

        body = page(client, "/settings/")
        for name, spec in PROVIDERS.items():
            assert name in body
            assert spec.model in body

    def test_it_never_renders_a_credential(
        self,
        records: MemoryRecordStore,
        blobs: MemoryBlobStore,
        registry: TargetRegistry,
        no_config_file: Any,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """A key on the page would leak to anyone who opens it.

        The web UI holds no authentication today, so this is the test that matters most.
        The page states the variable name and the resolved state, and never the value.

        :param records: The record store.
        :param blobs: The blob store.
        :param registry: The target library.
        :param no_config_file: Keeps a developer's own config file out of the test.
        :param monkeypatch: The pytest environment patcher.
        """
        monkeypatch.setenv("ANTHROPIC_API_KEY", FAKE_KEY)
        seed(records, blobs)
        body = page(make_app(records, blobs, registry).test_client(), "/settings/")
        assert FAKE_KEY not in body
        assert "ANTHROPIC_API_KEY" in body
        assert "secret" in body

    def test_an_unset_credential_reads_unset(self, client: FlaskClient) -> None:
        """An operator looking at a stuck loop needs the reason, not only the state."""
        body = page(client, "/settings/")
        assert "unset" in body
        assert "ANTHROPIC_API_KEY" in body

    def test_a_configured_backend_appears(
        self,
        records: MemoryRecordStore,
        blobs: MemoryBlobStore,
        registry: TargetRegistry,
        no_config_file: Any,
    ) -> None:
        """A ``[providers]`` entry has to show beside the shipped backends.

        :param records: The record store.
        :param blobs: The blob store.
        :param registry: The target library.
        :param no_config_file: Keeps a developer's own config file out of the test.
        """
        seed(records, blobs)
        app = make_app(records, blobs, registry, providers={"vllm": VLLM})
        body = page(app.test_client(), "/settings/")
        assert "vllm:qwen3-coder-30b" in body
        assert "configured, openai-compatible" in body
        assert "VLLM_BASE_URL" in body

    def test_an_adjusted_backend_says_so(
        self,
        records: MemoryRecordStore,
        blobs: MemoryBlobStore,
        registry: TargetRegistry,
        no_config_file: Any,
    ) -> None:
        """An adjusted entry reads the same as the shipped one apart from one value.

        Without the marker an operator cannot tell a setting that took effect from one
        that did nothing.

        :param records: The record store.
        :param blobs: The blob store.
        :param registry: The target library.
        :param no_config_file: Keeps a developer's own config file out of the test.
        """
        seed(records, blobs)
        app = make_app(
            records,
            blobs,
            registry,
            providers={"ollama": {"base_url": "http://gpu-box.internal:11434/v1"}},
        )
        body = page(app.test_client(), "/settings/")
        assert "adjusted by [providers.ollama]" in body
        assert "http://gpu-box.internal:11434/v1" in body

    def test_it_maps_a_role_to_its_backend(self, client: FlaskClient) -> None:
        """Council code names a role, so the page has to resolve the role to a backend."""
        body = page(client, "/settings/")
        assert "councilor.fast" in body
        assert "fireworks" in body

    def test_a_role_on_an_unknown_prefix_says_so(
        self,
        records: MemoryRecordStore,
        blobs: MemoryBlobStore,
        registry: TargetRegistry,
        no_config_file: Any,
    ) -> None:
        """pydantic-ai reads more prefixes than sodbreak declares.

        So the page makes no claim about a prefix the registry does not hold. It reports
        that rather than raising, because a page that raises reaches a person as a 500.

        :param records: The record store.
        :param blobs: The blob store.
        :param registry: The target library.
        :param no_config_file: Keeps a developer's own config file out of the test.
        """
        seed(records, blobs)
        app = make_app(records, blobs, registry, models={"councilor.fast": "groq:llama"})
        body = page(app.test_client(), "/settings/")
        assert "not in the registry" in body

    def test_it_reports_a_missing_configuration_file(self, client: FlaskClient) -> None:
        """A value that surprises a reader usually comes from a file they forgot."""
        body = page(client, "/settings/")
        assert "config/sodbreak.toml" in body
        assert "missing" in body

    def test_it_reports_a_configuration_file_it_found(
        self,
        client: FlaskClient,
        no_config_file: Any,
    ) -> None:
        """The page reads the real filesystem, so a present file has to read as found.

        :param client: The client over the seeded application.
        :param no_config_file: The temporary working directory the loader searches.
        """
        (no_config_file / "sodbreak.toml").write_text("[project]\n", encoding="utf-8")
        assert "found" in page(client, "/settings/")

    def test_the_configuration_block_masks_a_secret(self, client: FlaskClient) -> None:
        """``Settings.redacted`` supplies the block, and this test proves it was used."""
        body = page(client, "/settings/")
        assert "a key for the tests" not in body
        assert "**********" in body

    @pytest.mark.parametrize(
        ("required", "resolved", "state"),
        [
            (True, True, "pass"),
            (True, False, "fail"),
            (False, False, "none"),
            (False, True, "pass"),
        ],
    )
    def test_an_unset_optional_value_is_not_a_fault(
        self,
        required: bool,
        resolved: bool,
        state: str,
    ) -> None:
        """The row state has three values, and the middle one carries the point.

        Every backend ships an optional value. A row per unset optional value marked as a
        failure would outnumber the real failure and bury it.

        :param required: Whether a run needs the value.
        :param resolved: Whether the check found the value.
        :param state: The state the row must carry.
        """
        from sodbreak.llm.providers import ProviderArg
        from sodbreak.web.views import settings as settings_view

        arg = ProviderArg(flag="--thing", env_var="THING", required=required)
        present = ("--thing",) if resolved else ()
        assert settings_view._argument(arg, present)["state"] == state

    def test_a_secret_renders_no_default(self) -> None:
        """A default on a secret would mean a credential reached a file this repo tracks."""
        from sodbreak.llm.providers import ProviderArg
        from sodbreak.web.views import settings as settings_view

        arg = ProviderArg(flag="--key", env_var="KEY", default="sk-whatever", secret=True)
        assert settings_view._argument(arg, ())["default"] == ""


class TestTheQueueSwitchOnTheSettingsPage:
    """The same control, on the page a person opens to ask what the worker is doing.

    One route serves both pages, so these tests cover what is different here. The redirect
    comes back to the settings page, and the section survives a record store that does not
    answer, because this is the page a person reads when something is broken.
    """

    def test_the_section_is_there(self, client: FlaskClient) -> None:
        body = page(client, f"{PP}/settings/")
        assert "The worker queue" in body
        assert "Pause the queue" in body

    def test_it_names_the_worker_beside_the_button(self, client: FlaskClient) -> None:
        """Deciding whether to hold the queue needs to know whether anything is running."""
        assert "is waiting for work" in page(client, f"{PP}/settings/")

    def test_a_pause_lands_on_the_project(
        self,
        client: FlaskClient,
        records: MemoryRecordStore,
    ) -> None:
        client.post(f"{PP}/project/pause", data={"pause": "Pause the queue", "back": "settings"})
        reader = StoreReader(records=records, blobs=MemoryBlobStore(), project_id=PROJECT_ID)
        assert reader.project().queue_paused is True

    def test_a_pause_comes_back_to_the_settings_page(self, client: FlaskClient) -> None:
        """A person who paused from here has lost their place on the dashboard."""
        response = client.post(
            f"{PP}/project/pause",
            data={"pause": "Pause the queue", "back": "settings"},
        )
        assert response.headers["Location"] == f"{PP}/settings/"

    def test_a_resume_comes_back_to_the_settings_page(self, client: FlaskClient) -> None:
        response = client.post(
            f"{PP}/project/pause",
            data={"resume": "Resume the queue", "back": "settings"},
        )
        assert response.headers["Location"] == f"{PP}/settings/"

    def test_the_page_then_offers_the_resume(self, client: FlaskClient) -> None:
        client.post(f"{PP}/project/pause", data={"pause": "Pause the queue", "back": "settings"})
        body = page(client, f"{PP}/settings/")
        assert "Resume the queue" in body
        assert "Pause the queue" not in body

    def test_the_form_carries_the_return_page(self, client: FlaskClient) -> None:
        """``hidden_tag`` has to render the field, or the redirect lands on the dashboard."""
        assert 'name="back"' in page(client, f"{PP}/settings/")
        assert 'value="settings"' in page(client, f"{PP}/settings/")

    def test_the_dashboard_form_carries_its_own(self, client: FlaskClient) -> None:
        """The default is the dashboard, so that page posts the key it was built with."""
        assert 'value="dashboard"' in page(client, f"{PP}/")

    def test_a_name_the_table_does_not_hold_returns_to_the_dashboard(
        self,
        client: FlaskClient,
        records: MemoryRecordStore,
    ) -> None:
        """A redirect target a person can edit is an open redirect.

        The field holds a key rather than a URL, and an unknown key falls back rather than
        refusing, because the write has already happened by the time the redirect is built.
        """
        response = client.post(
            f"{PP}/project/pause",
            data={"pause": "Pause the queue", "back": "https://example.invalid/"},
        )
        assert response.headers["Location"] == f"{PP}/"
        reader = StoreReader(records=records, blobs=MemoryBlobStore(), project_id=PROJECT_ID)
        assert reader.project().queue_paused is True

    def test_a_post_with_no_return_page_goes_to_the_dashboard(self, client: FlaskClient) -> None:
        """A form field a post omits reads as empty rather than as the default."""
        response = client.post(f"{PP}/project/pause", data={"pause": "Pause the queue"})
        assert response.headers["Location"] == f"{PP}/"

    def test_the_page_renders_when_the_store_does_not_answer(
        self,
        client: FlaskClient,
        records: MemoryRecordStore,
    ) -> None:
        """This is the page a person opens to work out why something is broken.

        A record store that does not answer is one of the things that can be broken, so the
        read is guarded. A 500 here would hide the backend table, which is the whole reason
        the page exists.
        """
        records.get = _refuse_get  # type: ignore[method-assign]
        body = page(client, f"{PP}/settings/")
        assert "did not answer" in body
        assert "Members" in body

    def test_it_offers_no_button_it_cannot_write(
        self,
        client: FlaskClient,
        records: MemoryRecordStore,
    ) -> None:
        """A control that cannot reach its record should not render as if it can."""
        records.get = _refuse_get  # type: ignore[method-assign]
        body = page(client, f"{PP}/settings/")
        assert "Pause the queue" not in body
        assert "Resume the queue" not in body

    def test_a_failed_read_reaches_the_log(
        self,
        client: FlaskClient,
        records: MemoryRecordStore,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        """The page says the store is quiet. The log says what the store said."""
        records.get = _refuse_get  # type: ignore[method-assign]
        with caplog.at_level("WARNING"):
            page(client, f"{PP}/settings/")
        assert "could not read the queue switch" in caplog.text


class TestCsrf:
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
        app = make_app(records, blobs, registry)
        app.config.update(WTF_CSRF_ENABLED=True)
        return app.test_client()

    @pytest.mark.parametrize(
        ("path", "data"),
        [
            (f"{PP}/project/proposal", {"confirm": "Confirm the change"}),
            (f"{PP}/questions/{ISSUE_KEY}/{OPEN_QUESTION_ID}/answer", {"answer": "yes"}),
            (f"{PP}/work/{ISSUE_KEY}/requeue", {"requeue": "Try again"}),
            (f"{PP}/work/{ISSUE_KEY}/start", {"start": "Start now"}),
            (f"{PP}/work/{ISSUE_KEY}/release", {"release": "Run once"}),
            (f"{PP}/cycles/{CYCLE_ID}/say", {"message": "fix the lint error"}),
            (f"{PP}/targets/{TARGET_IDS[1]}/ticket", {"request": "File this issue"}),
            (f"{PP}/targets/{TARGET_IDS[1]}/score", {"score": "Score this target"}),
            (f"{PP}/targets/score", {"score": "Score every active target"}),
            (f"{PP}/targets/maturity", {"maturity": "5"}),
            (f"{PP}/project/pause", {"pause": "Pause the queue"}),
        ],
    )
    def test_a_post_with_no_token_is_refused(
        self,
        guarded: FlaskClient,
        path: str,
        data: dict[str, str],
    ) -> None:
        """This is why the human writes arrive through a form rather than through the API.

        The requeue page is in this list on purpose. The API route of the same name carries
        a CSRF exemption, and the HTML route must not inherit it. The ticket route matters
        more than either, because it makes the worker write to a real Jira board.
        """
        assert guarded.post(path, data=data).status_code == 400

    def test_the_refusal_says_what_to_do(self, guarded: FlaskClient) -> None:
        """A bare werkzeug 400 names no cause, and a person reads it on a real failure.

        Two gunicorn workers with no configured secret key produce this on about half of
        every post. The log line reads ``The CSRF session token is missing``, and the page a
        person sees has to point at the fix rather than at nothing.
        """
        response = guarded.post(f"{PP}/work/{ISSUE_KEY}/requeue", data={"requeue": "Try again"})
        assert "Reload the page" in response.text

    def test_the_refusal_renders_the_site_page(self, guarded: FlaskClient) -> None:
        """The werkzeug default carries no navigation, so a person has nowhere to go."""
        response = guarded.post(f"{PP}/work/{ISSUE_KEY}/requeue", data={"requeue": "Try again"})
        assert "Go back to the project list" in response.text

    def test_the_form_checks_the_token_too(
        self,
        records: MemoryRecordStore,
        blobs: MemoryBlobStore,
        registry: TargetRegistry,
        no_config_file: Any,
    ) -> None:
        """Two layers guard the write, and this test removes the outer one.

        ``CSRFProtect`` refuses the request before the handler runs, so the handler's own
        check never runs while both layers are on. Exempting the route proves the inner
        check still refuses, and that a person reads one sentence rather than a traceback.
        """
        seed(records, blobs)
        app = make_app(records, blobs, registry)
        app.config.update(WTF_CSRF_ENABLED=True)
        app.extensions["csrf"].exempt("sodbreak.web.views.dashboard.decide")
        response = app.test_client().post(
            f"{PP}/project/proposal",
            data={"confirm": "Confirm the change"},
            follow_redirects=True,
        )
        assert "that form is stale" in response.text
        reader = StoreReader(records=records, blobs=MemoryBlobStore(), project_id=PROJECT_ID)
        assert reader.project().maturity == make_state().maturity

    def test_the_requeue_form_checks_the_token_too(
        self,
        records: MemoryRecordStore,
        blobs: MemoryBlobStore,
        registry: TargetRegistry,
        no_config_file: Any,
    ) -> None:
        """The API route of this name is exempt, so the inner check carries the HTML route.

        The test exempts the view function rather than the blueprint, which leaves the
        handler's own token check as the only guard. It must still refuse, and a person must
        read one sentence rather than a traceback.
        """
        seed(records, blobs)
        put_work(records, make_work_item(status=WorkItemStatus.FAILED, leased=False))
        app = make_app(records, blobs, registry)
        app.config.update(WTF_CSRF_ENABLED=True)
        app.extensions["csrf"].exempt("sodbreak.web.views.work.requeue")
        response = app.test_client().post(
            f"{PP}/work/{ISSUE_KEY}/requeue",
            data={"requeue": "Try again"},
            follow_redirects=True,
        )
        assert "that form is stale" in response.text
        reader = StoreReader(records=records, blobs=blobs, project_id=PROJECT_ID)
        item = reader.work_item(ISSUE_KEY)
        assert item is not None
        assert item.status is WorkItemStatus.FAILED

    def test_the_start_form_checks_the_token_too(
        self,
        records: MemoryRecordStore,
        blobs: MemoryBlobStore,
        registry: TargetRegistry,
        no_config_file: Any,
    ) -> None:
        """The API route of this name is exempt, so the inner check carries the HTML route.

        The test exempts the view function rather than the blueprint, which leaves the
        handler's own token check as the only guard. It must still refuse, and the issue must
        keep waiting.
        """
        seed(records, blobs)
        put_work(
            records,
            make_work_item(status=WorkItemStatus.QUEUED, leased=False).model_copy(
                update={"jira_created_at": dt.datetime.now(tz=dt.UTC)}
            ),
        )
        app = make_app(records, blobs, registry)
        app.config.update(WTF_CSRF_ENABLED=True)
        app.extensions["csrf"].exempt("sodbreak.web.views.work.start")
        response = app.test_client().post(
            f"{PP}/work/{ISSUE_KEY}/start",
            data={"start": "Start this issue now"},
            follow_redirects=True,
        )
        assert "that form is stale" in response.text
        reader = StoreReader(records=records, blobs=blobs, project_id=PROJECT_ID)
        item = reader.work_item(ISSUE_KEY)
        assert item is not None
        assert item.skip_start_delay is False

    def test_the_release_form_checks_the_token_too(
        self,
        records: MemoryRecordStore,
        blobs: MemoryBlobStore,
        registry: TargetRegistry,
        no_config_file: Any,
    ) -> None:
        """Same shape as the start form, and the same inner check has to hold it.

        The test exempts the view function rather than the blueprint, which leaves the
        handler's own token check as the only guard. It must still refuse, and the issue must
        keep waiting.
        """
        seed(records, blobs)
        put_work(
            records,
            make_work_item(status=WorkItemStatus.QUEUED, leased=False).model_copy(
                update={"labels": [WAIT_LABEL]}
            ),
        )
        app = make_app(records, blobs, registry)
        app.config.update(WTF_CSRF_ENABLED=True)
        app.extensions["csrf"].exempt("sodbreak.web.views.work.release")
        response = app.test_client().post(
            f"{PP}/work/{ISSUE_KEY}/release",
            data={"release": "Run this issue once"},
            follow_redirects=True,
        )
        assert "that form is stale" in response.text
        reader = StoreReader(records=records, blobs=blobs, project_id=PROJECT_ID)
        item = reader.work_item(ISSUE_KEY)
        assert item is not None
        assert item.skip_wait_label is False

    def test_the_say_form_checks_the_token_too(
        self,
        records: MemoryRecordStore,
        blobs: MemoryBlobStore,
        registry: TargetRegistry,
        no_config_file: Any,
    ) -> None:
        """A stale token and a bad message fail one call, so each gets its own sentence.

        A person told to reload a page whose message was merely too long reloads for nothing.
        So this test asserts the stale sentence rather than the message one.
        """
        seed(records, blobs)
        app = make_app(records, blobs, registry)
        app.config.update(WTF_CSRF_ENABLED=True)
        app.extensions["csrf"].exempt("sodbreak.web.views.cycles.say")
        response = app.test_client().post(
            f"{PP}/cycles/{CYCLE_ID}/say",
            data={"message": "fix the lint error", "say": "Run another turn"},
            follow_redirects=True,
        )
        assert "that form is stale" in response.text
        assert ContinuationQueue(records=records).waiting_for(CYCLE_ID) is None

    def test_the_ticket_form_checks_the_token_too(
        self,
        records: MemoryRecordStore,
        blobs: MemoryBlobStore,
        registry: TargetRegistry,
        no_config_file: Any,
    ) -> None:
        """This route makes the worker write to a real Jira board, so both layers must hold."""
        seed(records, blobs)
        app = make_app(records, blobs, registry, jira=TICKET_JIRA)
        app.config.update(WTF_CSRF_ENABLED=True)
        app.extensions["csrf"].exempt("sodbreak.web.views.targets.ticket")
        response = app.test_client().post(
            f"{PP}/targets/{TARGET_IDS[1]}/ticket",
            data={"request": "File this issue"},
            follow_redirects=True,
        )
        assert "that form is stale" in response.text
        assert groom_of(app).get(TARGET_IDS[1]) is None

    def test_a_form_renders_its_token(self, guarded: FlaskClient) -> None:
        """A form with no token field could never be submitted."""
        response = guarded.get(f"{PP}/")
        assert "csrf_token" in response.text

    def test_a_refused_post_changes_nothing(
        self,
        guarded: FlaskClient,
        records: MemoryRecordStore,
    ) -> None:
        """A refused promotion must leave the maturity where it was."""
        guarded.post(f"{PP}/project/proposal", data={"confirm": "Confirm the change"})
        reader = StoreReader(records=records, blobs=MemoryBlobStore(), project_id=PROJECT_ID)
        assert reader.project().maturity == make_state().maturity


class TestRejectCycle:
    """A person sends a delivered cycle back from the work page or the cycle page."""

    @staticmethod
    def deliver(records: MemoryRecordStore) -> None:
        """Seed a done item whose latest cycle is done.

        :param records: The record store.
        """
        put_work(records, make_work_item(status=WorkItemStatus.DONE, leased=False))
        put_cycle(records, make_cycle())

    def test_the_work_page_offers_the_form_on_a_done_item(
        self, client: FlaskClient, records: MemoryRecordStore
    ) -> None:
        self.deliver(records)
        body = page(client, f"{PP}/work/{ISSUE_KEY}")
        assert "Reject the delivered cycle" in body
        assert f'value="{CYCLE_ID}"' in body

    def test_the_work_page_offers_nothing_on_a_running_item(self, client: FlaskClient) -> None:
        assert "Reject the delivered cycle" not in page(client, f"{PP}/work/{ISSUE_KEY}")

    def test_the_cycle_page_offers_the_form_on_the_latest_done_cycle(
        self, client: FlaskClient, records: MemoryRecordStore
    ) -> None:
        self.deliver(records)
        body = page(client, f"{PP}/cycles/{CYCLE_ID}")
        assert "Reject this cycle" in body
        assert 'name="back" value="cycle"' in body

    def test_the_cycle_page_offers_nothing_on_an_older_cycle(
        self, client: FlaskClient, records: MemoryRecordStore
    ) -> None:
        self.deliver(records)
        put_cycle(records, make_cycle(OLD_CYCLE_ID))
        assert "Reject this cycle" not in page(client, f"{PP}/cycles/{OLD_CYCLE_ID}")

    def test_the_post_requeues_and_flashes(
        self, client: FlaskClient, records: MemoryRecordStore
    ) -> None:
        self.deliver(records)
        response = client.post(
            f"{PP}/work/{ISSUE_KEY}/reject",
            data={"cycle_id": CYCLE_ID, "note": "wrong file", "reject": "Reject and run again"},
        )
        assert response.status_code == 302
        assert response.headers["Location"].endswith(f"/work/{ISSUE_KEY}")
        body = page(client, f"{PP}/work/{ISSUE_KEY}")
        assert "is back in the queue" in body
        assert "Rejected cycles" in body
        assert "wrong file" in body

    def test_a_post_from_the_cycle_page_returns_there(
        self, client: FlaskClient, records: MemoryRecordStore
    ) -> None:
        self.deliver(records)
        response = client.post(
            f"{PP}/work/{ISSUE_KEY}/reject",
            data={
                "cycle_id": CYCLE_ID,
                "note": "wrong file",
                "back": "cycle",
                "reject": "Reject and run again",
            },
        )
        assert response.headers["Location"].endswith(f"/cycles/{CYCLE_ID}")
        body = page(client, f"{PP}/cycles/{CYCLE_ID}")
        assert "rejected what this cycle delivered" in body
        assert "Reject this cycle" not in body

    def test_an_empty_note_is_refused(
        self, client: FlaskClient, records: MemoryRecordStore
    ) -> None:
        self.deliver(records)
        client.post(
            f"{PP}/work/{ISSUE_KEY}/reject",
            data={"cycle_id": CYCLE_ID, "note": "", "reject": "Reject and run again"},
        )
        body = page(client, f"{PP}/work/{ISSUE_KEY}")
        assert "the note is empty or too long" in body
        assert "Rejected cycles" not in body

    def test_a_stale_cycle_flashes_the_writer_refusal(
        self, client: FlaskClient, records: MemoryRecordStore
    ) -> None:
        self.deliver(records)
        client.post(
            f"{PP}/work/{ISSUE_KEY}/reject",
            data={"cycle_id": OLD_CYCLE_ID, "note": "no", "reject": "Reject and run again"},
        )
        assert "not the latest cycle" in page(client, f"{PP}/work/{ISSUE_KEY}")

    def test_the_ask_form_offers_every_kind(
        self, client: FlaskClient, records: MemoryRecordStore
    ) -> None:
        body = page(client, f"{PP}/cycles/{CYCLE_ID}")
        for value in ("turn", "pr", "report", "tickets", "ops", "rebase", "summary"):
            assert f'value="{value}"' in body

    def test_a_report_ask_is_queued_with_its_kind(
        self, client: FlaskClient, records: MemoryRecordStore
    ) -> None:
        client.post(
            f"{PP}/cycles/{CYCLE_ID}/say",
            data={"kind": "report", "message": "write it up", "say": "Ask"},
        )
        body = page(client, f"{PP}/cycles/{CYCLE_ID}")
        assert "the report ask is queued" in body
        assert ">report<" in body


class TestTheWeeklySummaryButton:
    """The work page lists the stored weeks and queues a summary ask for one of them."""

    def test_the_page_lists_the_weeks_and_offers_the_form(
        self, client: FlaskClient, records: MemoryRecordStore
    ) -> None:
        from sodbreak.models.work import CycleNote, IssueSummary
        from sodbreak.storage.base import Record, RecordKind
        from sodbreak.storage.keys import summary_key

        week = IssueSummary(
            issue_key=ISSUE_KEY,
            week="2026-W52",
            notes=[CycleNote(cycle_id=CYCLE_ID, finished_at=SEEDED_NOW, headline="feat: x")],
            comment_id="10001",
            revision=2,
        )
        pk, sk = summary_key(ISSUE_KEY, "2026-W52")
        records.put(
            Record(pk=pk, sk=sk, kind=RecordKind.SUMMARY, data=week.model_dump(mode="json"))
        )
        body = page(client, f"{PP}/work/{ISSUE_KEY}")
        assert "Weekly summary" in body
        assert "2026-W52" in body
        assert "posted as 10001" in body
        assert "Post the weekly summary" in body
        assert 'value="2026-W52"' in body

    def test_an_unposted_week_says_so(
        self, client: FlaskClient, records: MemoryRecordStore
    ) -> None:
        from sodbreak.models.work import IssueSummary
        from sodbreak.storage.base import Record, RecordKind
        from sodbreak.storage.keys import summary_key

        week = IssueSummary(issue_key=ISSUE_KEY, week="2026-W51")
        pk, sk = summary_key(ISSUE_KEY, "2026-W51")
        records.put(
            Record(pk=pk, sk=sk, kind=RecordKind.SUMMARY, data=week.model_dump(mode="json"))
        )
        assert "not posted" in page(client, f"{PP}/work/{ISSUE_KEY}")

    def test_the_post_queues_a_summary_ask_on_the_latest_cycle(
        self, client: FlaskClient, records: MemoryRecordStore
    ) -> None:
        from sodbreak.loop.continuations import ContinuationQueue
        from sodbreak.models.cycle import AskKind
        from test_web_api import DEV_USER

        client.post(
            f"{PP}/work/{ISSUE_KEY}/summary",
            data={"week": "2026-W52", "post": "Post the weekly summary"},
        )
        waiting = ContinuationQueue(records=records, project_id=PROJECT_ID).waiting()
        assert len(waiting) == 1
        assert waiting[0].kind is AskKind.SUMMARY
        assert waiting[0].message == "2026-W52"
        assert waiting[0].cycle_id == CYCLE_ID
        assert waiting[0].asked_by == DEV_USER
        assert "posts the 2026-W52 summary" in page(client, f"{PP}/work/{ISSUE_KEY}")

    def test_an_item_with_no_cycle_has_nothing_to_post(
        self, client: FlaskClient, records: MemoryRecordStore
    ) -> None:
        put_work(records, make_work_item().model_copy(update={"cycle_ids": []}))
        body = page(client, f"{PP}/work/{ISSUE_KEY}")
        assert "no week to post" in body
        assert "Post the weekly summary" not in body
        client.post(
            f"{PP}/work/{ISSUE_KEY}/summary",
            data={"week": "2026-W52", "post": "Post the weekly summary"},
        )
        assert "has run no cycle" in page(client, f"{PP}/work/{ISSUE_KEY}")

    def test_a_second_ask_while_one_waits_is_refused(
        self, client: FlaskClient, records: MemoryRecordStore
    ) -> None:
        for _ in range(2):
            client.post(
                f"{PP}/work/{ISSUE_KEY}/summary",
                data={"week": "2026-W52", "post": "Post the weekly summary"},
            )
        assert "already" in page(client, f"{PP}/work/{ISSUE_KEY}")
