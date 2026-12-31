"""A user, a role, a session, an API token, and the principal a request resolves to.

Identity comes from an OIDC provider. sodbreak owns no password and no second factor. It owns
the session that follows a login, the API tokens a person mints, and the roles a project
grants. Those are the four records here.

**A user id is an email address, lower cased.** A role is granted before a person's first
login, so the id has to be something an owner already knows. The OIDC ``sub`` is pinned on
the first login, and :class:`User.subject` holds it. A later login whose ``sub`` differs is
refused until an admin resets the pin, which closes the account takeover hole that an email
as an id would otherwise open. A service principal carries ``svc:`` and a slug instead, and an
external issuer maps onto one.

**A role belongs to a project, and the project record holds it.** :class:`Role` has three
values and they nest. A watcher reads. An actor runs things: a requeue, an ask, a score, an
answer. An owner configures the project as well. The platform admin flag sits on the user,
because platform settings and user management belong to no project.

:class:`Principal` is the one runtime object. It never reaches the store. The web gate builds
one per request from a session cookie, a bearer token, or the dev user, and every
authorization check reads :meth:`Principal.can`.

:var EMAIL_PATTERN: The shape a human user id takes.
:var SERVICE_PREFIX: What a service principal id starts with.
:var SERVICE_ID_PATTERN: The shape a service principal id takes.
"""

from __future__ import annotations

import enum
import re
from datetime import datetime

from pydantic import BaseModel, Field, field_validator

__all__ = [
    "EMAIL_PATTERN",
    "SERVICE_ID_PATTERN",
    "SERVICE_PREFIX",
    "ApiToken",
    "Principal",
    "Role",
    "Session",
    "User",
    "UserKind",
    "Via",
    "normalize_user_id",
]

#: The shape a human user id takes. It is deliberately loose. The provider validated the
#: address, and this only has to refuse a value that is clearly not one.
EMAIL_PATTERN = re.compile(r"^[^\s@]+@[^\s@]+\.[^\s@]+$")

#: What a service principal id starts with. An external issuer maps onto one of these.
SERVICE_PREFIX = "svc:"

#: The shape a service principal id takes: the prefix and a lower case hyphenated slug.
SERVICE_ID_PATTERN = re.compile(r"^svc:[a-z0-9]+(-[a-z0-9]+)*$")


def normalize_user_id(value: str) -> str:
    """Return a user id in the one spelling the store keys on.

    An email address is case insensitive in practice, and a provider returns whatever case a
    person typed at signup. One spelling keeps one person from becoming two records.

    :param value: The id as typed or as the provider returned it.
    :raises ValueError: The value is neither an email address nor a service id.
    :returns: The stripped, lower cased id.
    """
    folded = value.strip().casefold()
    if not folded:
        raise ValueError("a user id cannot be empty")
    if EMAIL_PATTERN.match(folded) or SERVICE_ID_PATTERN.match(folded):
        return folded
    raise ValueError(
        f"{value!r} is not a user id. A person is an email address, and a service "
        f"principal is {SERVICE_PREFIX} followed by a lower case slug"
    )


class Role(enum.StrEnum):
    """What one user may do inside one project.

    The three values nest. An owner can do everything an actor can, and an actor can do
    everything a watcher can. :meth:`covers` is the comparison every check uses, so a route
    that asks for an actor accepts an owner without listing both.
    """

    #: Read every page and every endpoint of the project.
    WATCHER = "watcher"
    #: Run things: requeue, start, release, answer, ask, score, ticket, reject, rebase.
    ACTOR = "actor"
    #: Configure the project: its settings, targets, models, budget, secrets, and members.
    OWNER = "owner"

    @property
    def rank(self) -> int:
        """Return where this role sits in the nesting.

        :returns: 0 for a watcher, 1 for an actor, 2 for an owner.
        """
        return _RANK[self]

    def covers(self, other: Role) -> bool:
        """Report whether this role includes everything another role may do.

        :param other: The role a route requires.
        :returns: True when this role is the same or wider.
        """
        return self.rank >= other.rank


_RANK: dict[Role, int] = {Role.WATCHER: 0, Role.ACTOR: 1, Role.OWNER: 2}


class UserKind(enum.StrEnum):
    """Whether a user is a person or a service principal."""

    HUMAN = "human"
    SERVICE = "service"


class Via(enum.StrEnum):
    """How a request proved who it is."""

    #: A session cookie, which a login through the OIDC provider opened.
    SESSION = "session"
    #: A bearer token sodbreak minted for one user.
    TOKEN = "token"
    #: A bearer token an external OIDC issuer signed, mapped onto a service principal.
    ISSUER = "issuer"
    #: The configured dev user. Every page request is that user, with no login.
    DEV = "dev"


class User(BaseModel):
    """One person or service principal the platform knows.

    :attr:`subject` is the pinned OIDC ``sub``. ``None`` means the person has never logged
    in, which is the state an owner's grant leaves a new user in.

    :attr:`is_admin` is the platform flag. It grants platform settings, user management, and
    every project, and the project ACL does not have to name an admin.
    """

    id: str = Field(min_length=1, description="The lower cased email, or svc: and a slug.")
    email: str = Field(default="", description="The address the provider reported.")
    display_name: str = Field(default="", description="The name the provider reported.")
    subject: str | None = Field(
        default=None,
        description="The OIDC sub pinned on first login. None until the first login.",
    )
    is_admin: bool = False
    kind: UserKind = UserKind.HUMAN
    disabled: bool = False
    created_at: datetime | None = None
    updated_at: datetime | None = None
    last_login_at: datetime | None = None

    @field_validator("id")
    @classmethod
    def _one_spelling(cls, value: str) -> str:
        """Normalize the id, so two spellings of one address cannot become two users.

        :param value: The id as supplied.
        :returns: The normalized id.
        """
        return normalize_user_id(value)

    @property
    def status(self) -> str:
        """Return the value the status index holds for this record.

        :returns: ``disabled`` when the account is off, otherwise ``active``.
        """
        return "disabled" if self.disabled else "active"

    def is_service(self) -> bool:
        """Report whether this is a service principal rather than a person.

        :returns: True for a service principal.
        """
        return self.kind is UserKind.SERVICE

    def label(self) -> str:
        """Return the name a page shows for this user.

        :returns: The display name when the provider gave one, otherwise the id.
        """
        return self.display_name or self.id


class Session(BaseModel):
    """One browser session, opened by a login and closed by a logout or by time.

    The record store is the authority. The cookie carries the user id and the session id
    alone, so a logout deletes this record and the cookie stops working everywhere at once.
    A new login always opens a new session rather than extending one, which closes session
    fixation.
    """

    id: str = Field(min_length=1)
    user_id: str = Field(min_length=1)
    created_at: datetime
    expires_at: datetime
    revoked_at: datetime | None = None
    user_agent: str = Field(default="", description="What the browser said it was, trimmed.")

    def is_live(self, now: datetime) -> bool:
        """Report whether this session still authenticates a request.

        :param now: The current time.
        :returns: True while the session is neither revoked nor expired.
        """
        return self.revoked_at is None and now < self.expires_at


class ApiToken(BaseModel):
    """One bearer token sodbreak minted for one user.

    The token itself is a JWT and the store never holds it. This record holds the ``jti`` so
    a revocation works, and the expiry so a page can list what is live. A request that
    carries a token whose ``jti`` has no record, or whose record is revoked, is anonymous.
    """

    jti: str = Field(min_length=1)
    user_id: str = Field(min_length=1)
    name: str = Field(min_length=1, description="What the person called it, such as 'laptop'.")
    created_at: datetime
    expires_at: datetime
    revoked_at: datetime | None = None
    last_used_at: datetime | None = None

    def is_live(self, now: datetime) -> bool:
        """Report whether this token still authenticates a request.

        :param now: The current time.
        :returns: True while the token is neither revoked nor expired.
        """
        return self.revoked_at is None and now < self.expires_at


class Principal(BaseModel):
    """Who a request is, and what they may do.

    This never reaches the store. The web gate builds one per request and every authorization
    check reads :meth:`can`. :attr:`roles` is resolved from the enabled projects' ACLs at
    build time, so a check costs no read.
    """

    user: User
    via: Via
    roles: dict[str, Role] = Field(
        default_factory=dict,
        description="One entry per project the user holds a role in.",
    )

    @property
    def id(self) -> str:
        """Return the user id, which every write records as the actor.

        :returns: The user id.
        """
        return self.user.id

    @property
    def is_admin(self) -> bool:
        """Report whether this principal holds the platform flag.

        :returns: True for an admin.
        """
        return self.user.is_admin

    def role_in(self, project_id: str) -> Role | None:
        """Return the role this principal holds in one project.

        An admin reads as an owner everywhere, because the platform flag grants every project.

        :param project_id: The project.
        :returns: The role, or ``None`` when the user holds none.
        """
        if self.is_admin:
            return Role.OWNER
        return self.roles.get(project_id)

    def can(self, project_id: str, role: Role | str) -> bool:
        """Report whether this principal may act at one role in one project.

        :param project_id: The project the request names.
        :param role: The role the route requires. A template passes the word, so a plain
            string is accepted and read as the role it names.
        :returns: True when the held role covers the required one.
        """
        held = self.role_in(project_id)
        return held is not None and held.covers(Role(role))

    def project_ids(self) -> list[str]:
        """Return every project this principal holds a role in, in id order.

        An admin holds no explicit role, so this lists what the ACLs grant and nothing
        more. A page that lists an admin's projects reads the catalog instead.

        :returns: The project ids.
        """
        return sorted(self.roles)
