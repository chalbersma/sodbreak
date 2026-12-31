"""The Jira client, and the mapping from one issue onto one work item.

``atlassian-python-api`` does the HTTP work. It covers Jira Cloud and Jira Data Center,
and this module holds the differences between them.

Three decisions in this module need their reasons recorded.

**The client talks to API version 2 on both products.** Version 3 exists on Cloud, and it
represents a description and a comment as an Atlassian Document Format tree rather than as
text. Every write then has to build that tree. Version 2 takes and returns plain text on
both products, so one code path serves both. :func:`plain_text` still flattens a document
tree, because a site may answer with one and a crash in the mapping layer is a poor way to
find out.

**Cloud and Data Center authenticate differently.** Cloud wants an email address and an API
token through basic authentication. Data Center wants a personal access token as a bearer
token. Sending the wrong one gives a 401 that reads like a bad credential rather than like
a wrong scheme, so the client picks for the caller.

**Paging differs too.** Cloud pages a search with an opaque page token, and Data Center
pages with an offset and a total. :meth:`JiraClient.search` hides both behind one
generator.

The library is ``requests`` based rather than ``httpx`` based, so respx cannot intercept
it. The tests mount a recording transport adapter on an injected ``requests`` session
instead. :class:`JiraApi` makes that injection a contract rather than a trick.

:var FIELDS: The issue fields a work item needs. Asking for these beats asking for
    ``*all``, which returns every custom field a board ever grew.
"""

from __future__ import annotations

import io
import logging
from dataclasses import dataclass, field
from datetime import datetime
from typing import TYPE_CHECKING, Any, Protocol, runtime_checkable

from requests.exceptions import HTTPError, RequestException

from sodbreak.jira.queries import active_sprint_query, epic_queue
from sodbreak.models.work import WorkItem

if TYPE_CHECKING:  # pragma: no cover - import only for the type checker
    from collections.abc import Callable, Iterator
    from typing import BinaryIO

    import requests
    from pydantic import SecretStr

    from sodbreak.config import Settings

    # Both drafts are composed in modules that import this one, so the types arrive here for
    # the checker alone and no import cycle exists at run time. `create_issue` takes either,
    # because it reads `missing()`, `fields()` and `labels` and nothing else.
    from sodbreak.jira.groom import TicketDraft
    from sodbreak.jira.links import LinkDraft, PlanningDraft

    #: Anything :meth:`JiraClient.create_issue` can file.
    IssueDraft = TicketDraft | PlanningDraft

__all__ = [
    "CLOUD_HOSTS",
    "FIELDS",
    "MAX_DETAIL",
    "RETRY_STATUSES",
    "JiraApi",
    "JiraAuthError",
    "JiraClient",
    "JiraError",
    "JiraNotFoundError",
    "JiraUnavailableError",
    "looks_like_cloud",
    "plain_text",
    "raise_for_status",
]

LOGGER = logging.getLogger(__name__)

#: The issue fields one work item needs.
FIELDS = (
    "summary",
    "description",
    "issuetype",
    "priority",
    "labels",
    "status",
    "parent",
    "created",
    "updated",
    "resolutiondate",
)

#: How many issues one page holds, at most. Jira caps a search page at 100.
MAX_PAGE_SIZE = 100

#: The domains Atlassian serves Jira Cloud from. ``atlassian.net`` is the common one, and
#: it is not the only one. A site such as ``reltio.jira.com`` is Cloud too, and a test for
#: ``atlassian.net`` alone reads it as Data Center. Cloud then answers the bearer token with
#: ``403 Failed to parse Connect Session Auth Token``, which names no cause an operator can
#: act on. A customer owned domain still needs ``jira.cloud``, because no host test can
#: recognize one.
CLOUD_HOSTS = ("atlassian.net", "jira.com", "jira-dev.com", "atlassian.com")

#: The body of a Jira error page gets truncated to this many characters. A Jira error can
#: run to a whole HTML document, and a log line that long hides the failure.
MAX_DETAIL = 300


class JiraError(Exception):
    """A Jira call failed."""


class JiraAuthError(JiraError):
    """Jira refused the credential, or no credential is configured."""


class JiraNotFoundError(JiraError):
    """Jira holds no issue under that key."""


class JiraUnavailableError(JiraError):
    """Jira gave no usable answer, and the same call may work later.

    This is the transient half of :class:`JiraError`. A read timeout, a refused connection,
    a 429 and a 5xx all land here. Every one of them says the call did not get through,
    rather than that the call was wrong.

    A 400, a 401 and a 404 stay on the other classes. Jira answered those, and the answer
    will not change until somebody changes a setting.

    The split exists for one caller. :meth:`~sodbreak.worker.runner.ProjectWorker.run` waits and
    polls again on this class, and it ends the run on every other one. A worker that
    retried a wrong credential would hold a broken process open for minutes and then die
    anyway. See :data:`sodbreak.config.WorkerSettings.jira_backoff_seconds`.
    """


#: The statuses that mean Jira could not serve the call, rather than would not. A 429 is the
#: rate limiter, and sodbreak sends no ``Retry-After`` aware pause, so a wait is the only
#: answer it has. Every 5xx is the site's own fault and not the caller's.
RETRY_STATUSES = (429,)


def raise_for_status(status: int, body: str, *, what: str, hint: str = "") -> None:
    """Turn a Jira HTTP failure into the right :class:`JiraError`.

    ``atlassian-python-api`` raises ``requests.exceptions.HTTPError``, and it reports a
    body it cannot parse as ``Unknown error``. That message names no status, no URL, and
    no fix. This mirrors :func:`sodbreak.forges.base.raise_for_status`, so a Jira failure
    and a forge failure read the same way.

    :param status: The HTTP status code.
    :param body: The response body.
    :param what: What the call was doing, for the message.
    :param hint: One sentence on the likely repair. A 401 and a 403 add it, because both
        arrive from a wrong scheme as often as from a wrong credential.
    :raises JiraAuthError: The status is 401 or 403.
    :raises JiraNotFoundError: The status is 404.
    :raises JiraUnavailableError: The status is 429 or at or above 500.
    :raises JiraError: Any other status at or above 400.
    """
    if status < 400:
        return
    detail = body.strip().replace("\n", " ")[:MAX_DETAIL]
    message = f"{what} failed with HTTP {status}: {detail}"
    if status in (401, 403):
        raise JiraAuthError(f"{message}. {hint}" if hint else message)
    if status == 404:
        raise JiraNotFoundError(message)
    if status in RETRY_STATUSES or status >= 500:
        raise JiraUnavailableError(message)
    raise JiraError(message)


@runtime_checkable
class JiraApi(Protocol):
    """The part of ``atlassian.Jira`` that sodbreak calls.

    Ten methods out of several hundred. Naming them makes the test double small, and it
    makes the upgrade surface obvious when the library moves.

    Three of the ten carry a signature this project did not choose. ``issue_edit_comment``
    and ``add_attachment_object`` both take a keyword the library spells its own way, and
    ``remove_attachment`` takes an id rather than an issue key. A Protocol that tidied any of
    them would stop matching the call site.

    ``get_issue_types`` is deliberately absent. :meth:`JiraClient.create_issue` reads it off
    the API object when it is there, as a diagnostic for a rejected issue type, and it skips
    the diagnostic when it is not. A Protocol method would force every test double to carry
    a call that only ever logs.
    """

    def jql(self, jql: str, fields: Any = "*all", start: int = 0, limit: int | None = None) -> Any:
        """Search with an offset. This is the Data Center path."""
        ...

    def enhanced_jql(
        self,
        jql: str,
        fields: Any = "*all",
        nextPageToken: str | None = None,  # noqa: N803 - the library names it this way
        limit: int | None = None,
    ) -> Any:
        """Search with a page token. This is the Cloud path.

        The camel case argument name is not a style slip. ``atlassian-python-api`` spells
        it that way, and this Protocol has to match the call site.
        """
        ...

    def issue(self, key: str, fields: Any = "*all") -> Any:
        """Read one issue."""
        ...

    def issue_create(self, fields: dict) -> Any:
        """Create one issue from a field mapping.

        The argument is the whole ``fields`` object the REST route takes, so the caller
        names the project, the issue type, and the parent itself. The library declares the
        bare ``dict``, and this Protocol has to match the call site.
        """
        ...

    def issue_add_comment(self, issue_key: str, comment: str) -> Any:
        """Add one comment to an issue."""
        ...

    def create_issue_link(self, data: dict) -> Any:
        """Join two issues with one link.

        The argument is the whole request object the REST route takes, so the caller names
        the link type and both ends itself. :func:`~sodbreak.jira.links.causes_link` composes
        it. The library declares the bare ``dict``, and this Protocol has to match the call
        site.
        """
        ...

    def issue_get_comments(self, issue_id: str) -> Any:
        """Read every comment on an issue."""
        ...

    def issue_edit_comment(
        self,
        issue_key: str,
        comment_id: str,
        comment: str,
        visibility: dict[str, Any] | None = None,
        notify_users: bool = True,  # a positional boolean, because the library declares one
    ) -> Any:
        """Replace the body of one comment.

        ``notify_users`` is a positional boolean, which this project would not write. The
        library declares it that way and the call site has to match.
        """
        ...

    def add_attachment_object(
        self, issue_key: str, attachment: BinaryIO, filename: str | None = None
    ) -> Any:
        """Upload one file to an issue, from an open handle.

        This takes a handle rather than a path, which is why it is here and
        ``add_attachment`` is not. A path would name the file in Jira after whatever
        temporary file held the bytes, and a comment has to name the attachment.
        """
        ...

    def remove_attachment(self, attachment_id: str) -> Any:
        """Delete one attachment, by its own id rather than by an issue key."""
        ...


def looks_like_cloud(url: str) -> bool:
    """Guess which Jira product one URL serves.

    The guess reads the host against :data:`CLOUD_HOSTS`. Atlassian serves Cloud from more
    than one domain, so a test for ``atlassian.net`` alone reads ``reltio.jira.com`` as
    Data Center and sends the wrong authentication scheme.

    The guess stays a guess. Atlassian Cloud also serves a site from a domain the customer
    owns, and no host test can recognize one. So a wrong answer has two repairs. Set
    ``jira.cloud`` to override it, and read :meth:`JiraClient.product_hint`, which names
    that setting in every 401 and 403.

    ``GET /rest/api/2/serverInfo`` reports ``deploymentType`` and needs no credential. That
    is the authoritative answer, and this function makes no request on purpose. The client
    builds on the first call, so a probe here would put a network round trip in front of
    every command, including one that fails for an unrelated reason.

    :param url: The configured Jira URL.
    :returns: True when the host looks like a Cloud site.
    """
    host = url.split("//")[-1].split("/")[0].split(":")[0].casefold()
    return any(host == name or host.endswith(f".{name}") for name in CLOUD_HOSTS)


def plain_text(value: Any) -> str:
    """Flatten a Jira text field to plain text.

    API version 2 returns a string, which this returns unchanged. API version 3 returns an
    Atlassian Document Format tree, which this walks for its ``text`` nodes. A paragraph
    break becomes a newline, so a reader keeps the structure that matters.

    :param value: The field value, as a string, a document tree, or ``None``.
    :returns: The text. An unrecognized shape returns an empty string.
    """
    if value is None:
        return ""
    if isinstance(value, str):
        return value
    if isinstance(value, list):
        return "".join(plain_text(item) for item in value)
    if not isinstance(value, dict):
        return ""
    if "text" in value and isinstance(value["text"], str):
        return value["text"]
    inner = plain_text(value.get("content"))
    if value.get("type") in {"paragraph", "heading", "listItem", "blockquote"}:
        return f"{inner}\n"
    return inner


def _named(value: Any) -> str:
    """Read the ``name`` out of a Jira sub-object.

    :param value: The sub-object, such as ``{"name": "Bug"}``.
    :returns: The name, or an empty string.
    """
    if isinstance(value, dict):
        return str(value.get("name", ""))
    return ""


def _keyed(value: Any) -> str:
    """Read the ``key`` out of a Jira sub-object.

    A parent arrives as a whole issue object rather than as a key, so this is the second
    reader beside :func:`_named`. The parent carries both a key and a name, and the key is
    the one that identifies the epic.

    :param value: The sub-object, such as ``{"key": "ABC-12"}``.
    :returns: The key, or an empty string.
    """
    if isinstance(value, dict):
        return str(value.get("key", ""))
    return ""


def _category(value: Any) -> str:
    """Read the status category key out of a Jira status object.

    Jira nests the category inside the status, and ``FIELDS`` already asks for the status,
    so this costs no extra field. The key is one of ``new``, ``indeterminate``, and
    ``done``, and no board owner can rename it.

    :param value: The status sub-object, such as ``{"statusCategory": {"key": "done"}}``.
    :returns: The category key, or an empty string.
    """
    if not isinstance(value, dict):
        return ""
    category = value.get("statusCategory")
    if not isinstance(category, dict):
        return ""
    return str(category.get("key", ""))


def _timestamp(value: Any) -> datetime | None:
    """Read one Jira timestamp.

    Jira writes ``2026-12-27T14:46:48.000-0800`` on Data Center and a bare ``Z`` on some
    Cloud routes. :func:`datetime.datetime.fromisoformat` reads both on Python 3.11 and
    later, so this needs no hand written parser.

    An unreadable value returns ``None`` rather than raising. The start delay fails open on
    an absent create time, and one odd timestamp must not stop a whole poll.

    :param value: The raw field value.
    :returns: The time, or ``None``.
    """
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        return datetime.fromisoformat(value.strip())
    except ValueError:
        return None


@dataclass(slots=True)
class JiraClient:
    """Read issues from Jira, and write comments back.

    :ivar url: The site URL, with no trailing slash.
    :ivar user: The Cloud email address. Data Center ignores it.
    :ivar token: The API token or the personal access token.
    :ivar cloud: Which product this talks to.
    :ivar page_size: How many issues one search page holds.
    :ivar api: An injected API object. ``None`` builds one on the first call.
    :ivar session: An injected ``requests`` session. The tests mount an adapter on it.
    """

    url: str = ""
    user: SecretStr | None = None
    token: SecretStr | None = None
    cloud: bool = False
    page_size: int = 50
    api: JiraApi | None = None
    session: requests.Session | None = None
    project_key: str = ""
    _epic: str = field(default="", repr=False)

    @classmethod
    def from_settings(
        cls,
        settings: Settings,
        *,
        api: JiraApi | None = None,
        session: requests.Session | None = None,
    ) -> JiraClient:
        """Build the client from the resolved settings.

        :param settings: The resolved settings.
        :param api: An API object to use instead of a new one.
        :param session: A ``requests`` session for the new API object to use.
        :returns: The client.
        """
        jira = settings.jira
        cloud = looks_like_cloud(jira.url) if jira.cloud is None else jira.cloud
        return cls(
            url=jira.url.rstrip("/"),
            user=settings.jira_user,
            token=settings.jira_token,
            cloud=cloud,
            page_size=min(jira.page_size, MAX_PAGE_SIZE),
            api=api,
            session=session,
            project_key=jira.project_key,
            _epic=jira.epic,
        )

    @property
    def epic(self) -> str:
        """Return the epic the queue reads.

        :returns: The epic key from ``jira.epic``, or an empty string.
        """
        return self._epic

    @property
    def default_jql(self) -> str:
        """Return the composed work queue.

        The query is derived from ``jira.epic`` rather than configured.
        :func:`~sodbreak.jira.queries.epic_queue` holds the composition and states why each
        clause is there.

        :returns: The query. An empty epic returns an empty string, and :meth:`search`
            reports it.
        """
        return epic_queue(self._epic)

    def ensure_api(self) -> JiraApi:
        """Return the API object, building it on the first call.

        The two products need different authentication, so this is where the product
        difference turns into a keyword argument.

        :raises JiraError: ``jira.url`` is empty.
        :raises JiraAuthError: No token is configured.
        :returns: The API object.
        """
        if self.api is not None:
            return self.api
        if not self.url:
            raise JiraError(
                "jira.url is empty. The site is private, so the tracked configuration file "
                "leaves it blank. Set it in config/sodbreak.local.toml, or export "
                "SODBREAK_JIRA_URL."
            )
        token = self.token.get_secret_value() if self.token is not None else ""
        if not token:
            raise JiraAuthError(
                "No Jira token. Set SODBREAK_JIRA_TOKEN in .envrc and run direnv allow."
            )
        from atlassian import Jira  # imported here so a test needs no network stack

        if self.cloud:
            user = self.user.get_secret_value() if self.user is not None else ""
            if not user:
                raise JiraAuthError(
                    "Jira Cloud needs an email address. Set SODBREAK_JIRA_USER in .envrc."
                )
            built = Jira(
                url=self.url,
                username=user,
                password=token,
                cloud=True,
                api_version="2",
                session=self.session,
            )
        else:
            built = Jira(
                url=self.url,
                token=token,
                cloud=False,
                api_version="2",
                session=self.session,
            )
        self.api = built
        return built

    def browse_url(self, issue_key: str) -> str:
        """Return the page a person opens to read one issue.

        :param issue_key: The Jira issue key.
        :returns: The URL, or an empty string when no site is configured.
        """
        if not self.url:
            return ""
        return f"{self.url}/browse/{issue_key}"

    def product_hint(self) -> str:
        """Name the scheme sodbreak sent, and the setting that changes it.

        A 401 and a 403 both arrive from a wrong product guess as often as from a wrong
        credential, and the two read the same. So every one of them carries this sentence.

        :returns: One sentence for the operator.
        """
        if self.cloud:
            return (
                "sodbreak read the site as Jira Cloud, so it sent SODBREAK_JIRA_USER and "
                "SODBREAK_JIRA_TOKEN as basic authentication against the site host. Check that "
                "the token belongs to that email address. Check that the token carries no "
                "scopes, because a scoped token authenticates against "
                "api.atlassian.com/ex/jira/<cloudId> alone and reads as anonymous here. The "
                "token list at id.atlassian.com offers 'View scopes' on a scoped token. Set "
                "jira.cloud = false for a Data Center site."
            )
        return (
            "sodbreak read the site as Jira Data Center, so it sent SODBREAK_JIRA_TOKEN as a "
            "bearer token. A Cloud site refuses that scheme and answers 403 'Failed to parse "
            "Connect Session Auth Token'. Set jira.cloud = true for a Cloud site, because "
            "looks_like_cloud reads the host and a customer owned domain defeats it."
        )

    def _call(self, what: str, call: Callable[[], Any]) -> Any:
        """Run one API call, and turn a transport failure into a :class:`JiraError`.

        ``atlassian-python-api`` raises ``requests.exceptions.HTTPError``. Its message holds
        whatever the site put in the body, and a body it cannot parse reports as ``Unknown
        error``. The status never reaches the message, so the caller learns nothing. This
        reads the status off the response and routes it through :func:`raise_for_status`.

        :param what: What the call was doing, for the message.
        :param call: The call itself, as a thunk.
        :raises JiraError: The call failed. The subclass follows the status.
        :returns: Whatever the call returned.
        """
        try:
            return call()
        except HTTPError as exc:
            response = getattr(exc, "response", None)
            status = int(getattr(response, "status_code", 0) or 0)
            body = str(getattr(response, "text", "") or exc)
            raise_for_status(status, body, what=what, hint=self.product_hint())
            raise JiraError(f"{what} failed: {exc}") from exc
        except RequestException as exc:
            # No HTTP status at all, so the call never got an answer. A read timeout and a
            # refused connection both arrive here, and both may work on the next try.
            raise JiraUnavailableError(f"{what} failed to reach {self.url}: {exc}") from exc

    def _page(self, jql: str, *, start: int, token: str | None) -> dict[str, Any]:
        """Read one search page from whichever product this talks to.

        :param jql: The query.
        :param start: The offset, for the Data Center path.
        :param token: The page token, for the Cloud path.
        :raises JiraError: Jira answered with no object.
        :returns: The page.
        """
        api = self.ensure_api()
        fields = list(FIELDS)
        what = f"A Jira search for {jql!r}"
        if self.cloud:
            page = self._call(
                what,
                lambda: api.enhanced_jql(
                    jql, fields=fields, nextPageToken=token, limit=self.page_size
                ),
            )
        else:
            page = self._call(
                what, lambda: api.jql(jql, fields=fields, start=start, limit=self.page_size)
            )
        if not isinstance(page, dict):
            raise JiraError(f"A Jira search for {jql!r} returned no object")
        return page

    def search(self, jql: str | None = None, *, max_issues: int | None = None) -> Iterator[dict]:
        """Yield every issue one query matches, one page at a time.

        A generator rather than a list, because a board may hold thousands of issues and
        the queue stops at the first claimable one.

        :param jql: The query. ``None`` composes one from ``jira.epic``.
        :param max_issues: Stop after this many issues.
        :raises JiraError: Jira answered with no object, or no epic is configured.
        :yields: One raw issue object per matched issue.
        """
        query = jql if jql is not None else self.default_jql
        if not query:
            raise JiraError(
                "jira.epic is empty, so sodbreak can compose no work queue. The epic is "
                "private, so the tracked configuration file leaves it blank. Set it in "
                "config/sodbreak.local.toml, or export SODBREAK_JIRA_EPIC."
            )
        seen = 0
        start = 0
        token: str | None = None
        while True:
            page = self._page(query, start=start, token=token)
            issues = page.get("issues") or []
            for issue in issues:
                yield issue
                seen += 1
                if max_issues is not None and seen >= max_issues:
                    return
            if not issues:
                return
            if self.cloud:
                token = page.get("nextPageToken")
                if not token:
                    return
            else:
                start += len(issues)
                total = page.get("total")
                if total is None or start >= int(total):
                    return

    def active_sprint_keys(self) -> set[str]:
        """Read which issues under the epic sit in an open sprint.

        Sprint is a per instance custom field, so this asks Jira with
        :func:`~sodbreak.jira.queries.active_sprint_query` rather than reading the field. See
        that function for why.

        **A failure here returns an empty set rather than raising.** Not every board runs
        sprints, and a board that does not makes the ``sprint`` field unknown, which Jira
        answers with a 400. That is a filter on one web page. The queue is what reads this,
        and a queue that stopped polling because a filter has no answer would be the worse
        failure by a wide margin.

        :returns: The issue keys in an open sprint. An empty set means none, or means Jira
            could not answer, and the caller cannot tell those apart on purpose.
        """
        query = active_sprint_query(self._epic)
        if not query:
            return set()
        try:
            return {
                str(issue["key"])
                for issue in self.search(query)
                if isinstance(issue.get("key"), str)
            }
        except (JiraError, RequestException) as exc:
            LOGGER.warning(
                "Jira could not answer which issues are in an open sprint, so the sprint "
                "filter reports none: %s",
                exc,
            )
            return set()

    def get_issue(self, issue_key: str) -> dict[str, Any]:
        """Read one issue.

        :param issue_key: The Jira issue key.
        :raises JiraNotFoundError: Jira holds no issue under that key.
        :returns: The raw issue object.
        """
        api = self.ensure_api()
        found = self._call(
            f"Reading Jira issue {issue_key}",
            lambda: api.issue(issue_key, fields=",".join(FIELDS)),
        )
        if not isinstance(found, dict) or not found.get("key"):
            raise JiraNotFoundError(f"Jira holds no issue {issue_key}")
        return found

    def work_item(self, issue: dict[str, Any]) -> WorkItem:
        """Map one raw issue onto one work item.

        Every text field here is untrusted input. Anyone who can edit an issue can write
        into it, and that text reaches a model prompt. The mapping does not sanitize, and
        it is not the place to: the Act stage runs behind ``PromptInjectionDefender`` and
        inside a sandbox, which is where the defense belongs.

        :param issue: The raw issue object.
        :raises JiraError: The object carries no key.
        :returns: The work item.
        """
        key = issue.get("key")
        if not key:
            raise JiraError("A Jira issue object carries no key")
        fields = issue.get("fields") or {}
        return WorkItem(
            key=str(key),
            summary=plain_text(fields.get("summary")).strip(),
            description=plain_text(fields.get("description")).strip(),
            issue_type=_named(fields.get("issuetype")),
            priority=_named(fields.get("priority")),
            labels=[str(label) for label in fields.get("labels") or []],
            url=self.browse_url(str(key)),
            jira_status=_named(fields.get("status")),
            status_category=_category(fields.get("status")),
            parent_key=_keyed(fields.get("parent")),
            jira_created_at=_timestamp(fields.get("created")),
            jira_updated_at=_timestamp(fields.get("updated")),
            resolved_at=_timestamp(fields.get("resolutiondate")),
        )

    def work_items(
        self, jql: str | None = None, *, max_issues: int | None = None
    ) -> list[WorkItem]:
        """Read one query straight into work items.

        :param jql: The query. ``None`` composes one from ``jira.epic``.
        :param max_issues: Stop after this many issues.
        :returns: The work items, in the order Jira returned them.
        """
        return [self.work_item(issue) for issue in self.search(jql, max_issues=max_issues)]

    def create_issue(self, draft: IssueDraft) -> WorkItem:
        """File one drafted issue, and read it back as a work item.

        The create is the one irreversible step in the groom pass, so it carries two rules
        the other calls do not.

        **A rejection is reported whole.** :func:`raise_for_status` truncates a body to
        :data:`MAX_DETAIL` characters, because a Jira error page can run to a whole HTML
        document. A create rejection is the exception. A project with mandatory fields names
        every one of them in the body, and that list is exactly what a person has to read.
        So this reads the body itself and raises a :class:`JiraError` holding all of it.

        **A rejection also logs the issue types.** The commonest cause is an issue type the
        project does not offer, and the error names what sodbreak sent rather than what the
        board allows. So the log line names both.

        The issue is read back rather than assembled from the draft. Jira fills the status,
        the create time, and the status category, and the queue reads all three.

        :param draft: The composed issue.
        :raises JiraError: The draft names no project, epic, or issue type, or Jira refused
            the create, or the answer carries no key.
        :returns: The filed issue, as a work item.
        """
        missing = draft.missing()
        if missing:
            raise JiraError(f"sodbreak can file no framework issue: {missing}")
        api = self.ensure_api()
        try:
            answer = api.issue_create(draft.fields())
        except HTTPError as exc:
            raise JiraError(self._create_failed(exc, draft)) from exc
        except RequestException as exc:
            raise JiraUnavailableError(
                f"Creating a Jira issue failed to reach {self.url}: {exc}"
            ) from exc
        key = answer.get("key") if isinstance(answer, dict) else None
        if not key:
            raise JiraError(
                "Jira accepted the create and returned no key, so sodbreak cannot tell "
                f"which issue it filed. Search the epic for the label {draft.labels[0]!r} "
                "before filing again."
            )
        return self.work_item(self.get_issue(str(key)))

    def _create_failed(self, exc: HTTPError, draft: IssueDraft) -> str:
        """Compose the message one refused create reports.

        :param exc: What ``atlassian-python-api`` raised.
        :param draft: The issue Jira refused.
        :returns: The message, holding the whole response body.
        """
        response = getattr(exc, "response", None)
        status = int(getattr(response, "status_code", 0) or 0)
        body = str(getattr(response, "text", "") or exc).strip()
        LOGGER.warning(
            "Jira refused a %r issue in project %s under %s with HTTP %s. The project offers: %s",
            draft.issue_type,
            draft.project_key,
            draft.parent,
            status,
            self.issue_type_names(),
        )
        return (
            f"Creating a {draft.issue_type!r} issue in project {draft.project_key} failed "
            f"with HTTP {status}: {body}"
        )

    def issue_type_names(self) -> str:
        """List the issue types this site offers, for an error message alone.

        A refused create names what sodbreak sent and not what the board allows, and
        ``jira.framework_type`` is the field a person then has to correct. So the rejection
        carries this list.

        The call is best effort. It is absent from :class:`JiraApi` on purpose, it runs only
        after a failure, and a second failure here would hide the first one. So every fault
        returns a sentence rather than raising.

        :returns: The type names, comma separated, or one sentence saying why not.
        """
        read = getattr(self.api, "get_issue_types", None)
        if read is None:
            return "unknown, because this Jira object offers no get_issue_types"
        try:
            found = read()
        except Exception as exc:  # a diagnostic must never raise over the fault it explains
            return f"unknown, because reading the issue types also failed: {exc}"
        if not isinstance(found, list):
            return "unknown, because Jira returned no list of issue types"
        names = sorted({_named(entry) for entry in found if _named(entry)})
        return ", ".join(names) if names else "unknown, because Jira named no issue type"

    def link_issues(self, draft: LinkDraft) -> None:
        """Join two issues with one link.

        Jira answers a create with ``201`` and an empty body, so there is nothing to return.
        A caller that wants the link back reads the issue.

        A refused link raises, and the caller decides what that means.
        :class:`~sodbreak.loop.errands.PlanningRun` catches it and keeps the child issue it
        already filed, because the issue is the work and the link is the trail. The commonest
        refusal is a link type name the site does not hold, which is
        ``jira.causes_link_type``, so the message names it.

        :param draft: The composed link, from :func:`~sodbreak.jira.links.causes_link`.
        :raises JiraError: Jira refused the link.
        """
        api = self.ensure_api()
        self._call(
            f"Linking Jira issue {draft.outward_key} to {draft.inward_key} as "
            f"{draft.link_type!r}, which is jira.causes_link_type",
            lambda: api.create_issue_link(draft.payload()),
        )

    def add_comment(self, issue_key: str, body: str) -> str:
        """Add one comment to an issue.

        :param issue_key: The Jira issue key.
        :param body: The comment text.
        :raises JiraError: The comment body is empty.
        :returns: The comment id, as a string. An unrecognized answer returns an empty
            string, because a posted comment with an unreadable id is still posted.
        """
        if not body.strip():
            raise JiraError("A Jira comment needs a body")
        api = self.ensure_api()
        answer = self._call(
            f"Commenting on Jira issue {issue_key}",
            lambda: api.issue_add_comment(issue_key, body),
        )
        if isinstance(answer, dict):
            return str(answer.get("id", ""))
        return ""

    def edit_comment(
        self, issue_key: str, comment_id: str, body: str, *, notify: bool = False
    ) -> bool:
        """Replace the body of one comment this project already posted.

        The default is quiet. A weekly summary comment gets edited once per cycle, and
        ``notify_users=True`` would email every watcher each time. A caller that wants the
        mail asks for it.

        A missing comment returns ``False`` rather than raising. A person may delete a
        comment at any time, and the caller's repair is to post a new one. Every other
        failure raises, exactly as :meth:`add_comment` does.

        :param issue_key: The Jira issue key.
        :param comment_id: The comment to replace.
        :param body: The new comment text.
        :param notify: Email the watchers.
        :raises JiraError: The comment body is empty, or Jira refused the write.
        :returns: True when Jira replaced the comment. False when no such comment exists.
        """
        if not body.strip():
            raise JiraError("A Jira comment needs a body")
        api = self.ensure_api()
        try:
            self._call(
                f"Editing comment {comment_id} on Jira issue {issue_key}",
                lambda: api.issue_edit_comment(issue_key, comment_id, body, notify_users=notify),
            )
        except JiraNotFoundError:
            return False
        return True

    def comments(self, issue_key: str, *, since_id: str | None = None) -> list[dict[str, Any]]:
        """Read the comments on one issue.

        :param issue_key: The Jira issue key.
        :param since_id: Return only the comments after this id. Jira numbers a comment id
            upward, so a numeric comparison orders them.
        :returns: The comments, oldest first.
        """
        api = self.ensure_api()
        answer = self._call(
            f"Reading the comments on Jira issue {issue_key}",
            lambda: api.issue_get_comments(issue_key),
        )
        found = answer.get("comments") or [] if isinstance(answer, dict) else []
        if since_id is None:
            return list(found)
        try:
            floor = int(since_id)
        except ValueError:
            return list(found)
        later = []
        for comment in found:
            try:
                number = int(comment.get("id", 0))
            except TypeError, ValueError:
                continue
            if number > floor:
                later.append(comment)
        return later

    def attach(self, issue_key: str, name: str, data: bytes) -> str:
        """Upload one file to an issue, under a name this project chooses.

        The name matters. A wiki markup comment embeds an image by name, so the caller
        has to know what Jira called the file. ``add_attachment`` takes a path and sends
        no name, which leaves Jira naming the file after the scratch file that held the
        bytes. So this wraps the bytes in a handle and names them.

        :param issue_key: The Jira issue key.
        :param name: The file name Jira shows, such as ``chart.png``.
        :param data: The file content.
        :raises JiraError: The file is empty, or Jira refused the upload.
        :returns: The attachment id, or an empty string when the answer is unreadable.
        """
        if not data:
            raise JiraError("A Jira attachment needs content")
        api = self.ensure_api()
        answer = self._call(
            f"Attaching {name} to Jira issue {issue_key}",
            lambda: api.add_attachment_object(issue_key, io.BytesIO(data), filename=name),
        )
        if isinstance(answer, list) and answer:
            answer = answer[0]
        if isinstance(answer, dict):
            return str(answer.get("id", ""))
        return ""

    def remove_attachment(self, attachment_id: str) -> None:
        """Delete one attachment.

        A missing attachment is the wanted state, so this swallows
        :class:`JiraNotFoundError`. The caller removes a chart it replaced, and a chart a
        person already deleted needs no second removal.

        :param attachment_id: The attachment to delete.
        :raises JiraError: Jira refused the delete for any other reason.
        """
        api = self.ensure_api()
        try:
            self._call(
                f"Removing Jira attachment {attachment_id}",
                lambda: api.remove_attachment(attachment_id),
            )
        except JiraNotFoundError:
            return

    @staticmethod
    def comment_text(comment: dict[str, Any]) -> str:
        """Read one comment body as text.

        :param comment: One comment object.
        :returns: The text.
        """
        return plain_text(comment.get("body")).strip()

    @staticmethod
    def comment_author(comment: dict[str, Any]) -> str:
        """Read who wrote one comment.

        :param comment: One comment object.
        :returns: The display name, or an empty string.
        """
        author = comment.get("author")
        if not isinstance(author, dict):
            return ""
        return str(author.get("displayName") or author.get("name") or "")
