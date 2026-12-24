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

from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Protocol, runtime_checkable

from sodbreak.models.work import WorkItem

if TYPE_CHECKING:  # pragma: no cover - import only for the type checker
    from collections.abc import Iterator

    import requests
    from pydantic import SecretStr

    from sodbreak.config import Settings

__all__ = [
    "FIELDS",
    "JiraApi",
    "JiraAuthError",
    "JiraClient",
    "JiraError",
    "JiraNotFoundError",
    "looks_like_cloud",
    "plain_text",
]

#: The issue fields one work item needs.
FIELDS = (
    "summary",
    "description",
    "issuetype",
    "priority",
    "labels",
    "status",
    "updated",
)

#: How many issues one page holds, at most. Jira caps a search page at 100.
MAX_PAGE_SIZE = 100


class JiraError(Exception):
    """A Jira call failed."""


class JiraAuthError(JiraError):
    """Jira refused the credential, or no credential is configured."""


class JiraNotFoundError(JiraError):
    """Jira holds no issue under that key."""


@runtime_checkable
class JiraApi(Protocol):
    """The part of ``atlassian.Jira`` that sodbreak calls.

    Four methods out of several hundred. Naming them makes the test double small, and it
    makes the upgrade surface obvious when the library moves.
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

    def issue_add_comment(self, issue_key: str, comment: str) -> Any:
        """Add one comment to an issue."""
        ...

    def issue_get_comments(self, issue_id: str) -> Any:
        """Read every comment on an issue."""
        ...


def looks_like_cloud(url: str) -> bool:
    """Guess which Jira product one URL serves.

    Every Jira Cloud site sits under ``atlassian.net``. A Data Center site sits on a host
    the operator chose. So the host name answers the question, and ``jira.cloud``
    overrides it when a proxy makes the guess wrong.

    :param url: The configured Jira URL.
    :returns: True when the URL looks like a Cloud site.
    """
    return "atlassian.net" in url.lower()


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
    _jql: str = field(default="", repr=False)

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
            _jql=jira.jql,
        )

    @property
    def default_jql(self) -> str:
        """Return the configured query.

        :returns: The JQL from ``jira.jql``.
        """
        return self._jql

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
        if self.cloud:
            page = api.enhanced_jql(jql, fields=fields, nextPageToken=token, limit=self.page_size)
        else:
            page = api.jql(jql, fields=fields, start=start, limit=self.page_size)
        if not isinstance(page, dict):
            raise JiraError(f"A Jira search for {jql!r} returned no object")
        return page

    def search(self, jql: str | None = None, *, max_issues: int | None = None) -> Iterator[dict]:
        """Yield every issue one query matches, one page at a time.

        A generator rather than a list, because a board may hold thousands of issues and
        the queue stops at the first claimable one.

        :param jql: The query. ``None`` uses ``jira.jql``.
        :param max_issues: Stop after this many issues.
        :raises JiraError: Jira answered with no object, or no query is configured.
        :yields: One raw issue object per matched issue.
        """
        query = jql if jql is not None else self._jql
        if not query:
            raise JiraError(
                "jira.jql is empty. The query is private, so the tracked configuration file "
                "leaves it blank. Set it in config/sodbreak.local.toml, or export "
                "SODBREAK_JIRA_JQL."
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

    def get_issue(self, issue_key: str) -> dict[str, Any]:
        """Read one issue.

        :param issue_key: The Jira issue key.
        :raises JiraNotFoundError: Jira holds no issue under that key.
        :returns: The raw issue object.
        """
        found = self.ensure_api().issue(issue_key, fields=",".join(FIELDS))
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
        )

    def work_items(
        self, jql: str | None = None, *, max_issues: int | None = None
    ) -> list[WorkItem]:
        """Read one query straight into work items.

        :param jql: The query. ``None`` uses ``jira.jql``.
        :param max_issues: Stop after this many issues.
        :returns: The work items, in the order Jira returned them.
        """
        return [self.work_item(issue) for issue in self.search(jql, max_issues=max_issues)]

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
        answer = self.ensure_api().issue_add_comment(issue_key, body)
        if isinstance(answer, dict):
            return str(answer.get("id", ""))
        return ""

    def comments(self, issue_key: str, *, since_id: str | None = None) -> list[dict[str, Any]]:
        """Read the comments on one issue.

        :param issue_key: The Jira issue key.
        :param since_id: Return only the comments after this id. Jira numbers a comment id
            upward, so a numeric comparison orders them.
        :returns: The comments, oldest first.
        """
        answer = self.ensure_api().issue_get_comments(issue_key)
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
