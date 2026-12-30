"""Cover the application factory.

One factory serves three callers. ``sodbreak serve`` calls it with resolved settings,
gunicorn reaches it through :mod:`sodbreak.web.wsgi`, and a test calls it with memory
stores. So a defect here reaches every caller at once.

:class:`TestErrorResponses` is the one class worth reading twice. flask-smorest registers
one handler for every :class:`werkzeug.exceptions.HTTPException`, and a handler registered
for one status code beats it. So the page handler has to check the request path, or the API
answers an HTML page to a JSON client.
"""

from __future__ import annotations

import json
import logging
from typing import TYPE_CHECKING, Any

import pytest

from sodbreak.config import Settings
from sodbreak.storage.memory import MemoryBlobStore, MemoryRecordStore
from sodbreak.web.app import SECRET_KEY_LENGTH, create_app, pretty_json
from sodbreak.web.context import EXTENSION_KEY, context
from test_web_reader import make_registry

if TYPE_CHECKING:
    from flask import Flask

PREFIX = "/api/v1"

#: The dev user, so a page renders with no login. The gate tests build their own app.
DEV = {"dev_user": "dev@example.invalid"}


def dev_settings(**overrides: Any) -> Settings:
    """Build settings that sign every request in as the dev user.

    :param overrides: Values that replace the defaults.
    :returns: The settings.
    """
    values: dict[str, Any] = {"auth": DEV}
    values.update(overrides)
    return Settings(**values)


def build(settings: Settings | None = None, **kwargs: Any) -> Flask:
    """Build an application over memory stores.

    :param settings: The settings. ``None`` loads them and adds the dev user, so a page
        renders without a login.
    :param kwargs: Extra arguments for the factory.
    :returns: The application.
    """
    kwargs.setdefault("records", MemoryRecordStore())
    kwargs.setdefault("blobs", MemoryBlobStore())
    kwargs.setdefault("registry", make_registry())
    if settings is None and "config_file" not in kwargs:
        settings = dev_settings()
    return create_app(settings, **kwargs)


@pytest.fixture
def app(no_config_file: Any) -> Flask:
    """Build one application with the default settings.

    :param no_config_file: Keeps a developer's own config file out of the test.
    :returns: The application.
    """
    return build()


class TestTheFactory:
    def test_it_builds_with_no_settings(self, app: Flask) -> None:
        """A gunicorn worker reaches the factory this way, through the wsgi module."""
        assert app.name == "sodbreak.web.app"

    def test_it_reads_a_config_file(self, config_file: Any) -> None:
        """A container mounts the file, and the environment overrides it."""
        app = build(config_file=str(config_file))
        with app.app_context():
            assert context().settings.project.id != ""

    def test_it_stores_the_context_under_one_key(self, app: Flask) -> None:
        """Every handler reads the context back through that key."""
        assert EXTENSION_KEY in app.extensions

    def test_the_context_holds_every_collaborator(self, app: Flask) -> None:
        """A missing one would raise on the first request rather than at startup."""
        held = app.extensions[EXTENSION_KEY]
        for name in (
            "settings",
            "records",
            "blobs",
            "reader",
            "registry",
            "catalog",
            "users",
            "sessions",
            "resolver",
        ):
            assert getattr(held, name) is not None

    def test_it_seeds_the_first_project(self, app: Flask) -> None:
        """A fresh store gets the project the settings describe, so every page has one."""
        with app.app_context():
            catalog = context().catalog
            assert catalog.get(context().settings.project.id) is not None

    def test_a_store_that_does_not_answer_still_builds(self, no_config_file: Any) -> None:
        """The health endpoint has to report the fault, so the factory must not raise."""
        from sodbreak.storage.base import StorageError

        class Broken(MemoryRecordStore):
            """A store that fails every read."""

            def get(self, *args: Any, **kwargs: Any) -> Any:
                """Fail.

                :raises StorageError: Always.
                """
                raise StorageError("the table is gone")

        app = build(records=Broken())
        assert app.test_client().get(f"{PREFIX}/health").status_code == 200

    def test_the_context_needs_an_application(self) -> None:
        """A handler outside a request context reads nothing, and the error says so."""
        with pytest.raises(RuntimeError):
            context()

    def test_a_foreign_application_is_refused(self) -> None:
        """A Flask application somebody else built holds no context, so the read fails loudly."""
        from flask import Flask as PlainFlask

        other = PlainFlask(__name__)
        other.extensions[EXTENSION_KEY] = "not a context"
        with other.app_context(), pytest.raises(RuntimeError, match="create_app"):
            context()

    def test_it_builds_the_stores_when_none_arrive(self, no_config_file: Any) -> None:
        """``sodbreak serve`` passes no store, so the factory builds the configured one."""
        settings = dev_settings(storage={"backend": "memory"}, web_secret_key="a key")
        app = create_app(settings, registry=make_registry())
        with app.app_context():
            assert context().reader.health()["status"] == "ok"


class TestConfiguration:
    def test_the_api_options_come_from_the_settings(self, no_config_file: Any) -> None:
        """flask-smorest reads them from ``app.config`` rather than from a constructor."""
        app = build(dev_settings(web={"api_title": "another name"}, web_secret_key="a key"))
        assert app.config["API_TITLE"] == "another name"

    def test_the_openapi_document_sits_under_the_api_prefix(self, app: Flask) -> None:
        """A client finds the document beside the endpoints it describes."""
        assert app.config["OPENAPI_URL_PREFIX"] == PREFIX
        assert app.test_client().get(f"{PREFIX}/openapi.json").status_code == 200

    @pytest.mark.parametrize(
        "name",
        ["project_id", "api_prefix", "htmx_url", "htmx_integrity"],
    )
    def test_every_template_global_is_set(self, app: Flask, name: str) -> None:
        """``base.html`` reads all four, so a missing one renders an empty attribute."""
        assert name in app.jinja_env.globals

    def test_htmx_comes_from_this_package_by_default(self, app: Flask) -> None:
        """The default loads no third party script, because the build ships in the wheel."""
        assert app.jinja_env.globals["htmx_url"] == "/static/htmx.min.js"

    def test_the_default_htmx_build_is_served(self, app: Flask) -> None:
        """A 404 here would leave every page without the script it asks for."""
        assert app.test_client().get("/static/htmx.min.js").status_code == 200

    def test_the_default_needs_no_integrity_check(self, app: Flask) -> None:
        """A same origin file needs none. :mod:`tests.test_web_assets` guards the bytes."""
        assert app.jinja_env.globals["htmx_integrity"] == ""

    def test_an_empty_url_loads_no_script(self, no_config_file: Any) -> None:
        """A deployment may still turn it off. Every page works with no htmx at all."""
        app = build(dev_settings(web={"htmx_url": ""}, web_secret_key="a key"))
        assert "<script" not in app.test_client().get("/").text

    def test_a_configured_htmx_url_reaches_the_page(self, no_config_file: Any) -> None:
        """A deployment names the URL and the hash the browser checks it against."""
        app = build(
            dev_settings(
                web={"htmx_url": "https://cdn.invalid/htmx.js", "htmx_integrity": "sha384-x"},
                web_secret_key="a key",
            )
        )
        body = app.test_client().get("/").text
        assert "https://cdn.invalid/htmx.js" in body
        assert "sha384-x" in body

    def test_the_debug_setting_reaches_the_application(self, no_config_file: Any) -> None:
        """``sodbreak serve --debug`` arrives through the settings, not through a flag."""
        assert build(dev_settings(web={"debug": True}, web_secret_key="a key")).debug

    def test_the_pretty_json_filter_is_registered(self, app: Flask) -> None:
        """The stage transcript page reads it, so an absent filter 500s that page."""
        assert "pretty_json" in app.jinja_env.filters


class TestThePrettyJsonFilter:
    """The transcript pages read a payload a person has to understand.

    Flask ships ``tojson``, and it escapes ``<``, ``>``, ``&``, and ``'`` so the result is
    safe inside a ``<script>`` element. A transcript holds shell commands, so that filter
    renders ``cd src && pytest`` unreadably. This one escapes nothing, and Jinja escapes the
    result as ordinary text instead.
    """

    def test_a_mapping_renders_indented(self) -> None:
        assert pretty_json({"tool": "shell"}) == '{\n  "tool": "shell"\n}'

    def test_the_keys_sort(self) -> None:
        """One order means two reads of one payload look the same."""
        assert list(json.loads(pretty_json({"b": 1, "a": 2}))) == ["a", "b"]

    @pytest.mark.parametrize("operator", ["&&", ">", "<", "'"])
    def test_a_shell_operator_stays_readable(self, operator: str) -> None:
        """``tojson`` turns each of these into an escape sequence."""
        assert operator in pretty_json({"command": f"pytest {operator} out"})

    def test_a_value_json_cannot_hold_becomes_text(self) -> None:
        """The value becomes text.

        ``default=str`` covers it, so the page renders rather than raising. A transcript line
        arrived as JSON, so nothing reaches this through the reader.
        """
        assert "object" in pretty_json({"at": object})


class TestTheSecretKey:
    def test_a_configured_key_is_used(self, no_config_file: Any) -> None:
        """One key across two gunicorn workers is what keeps a session working."""
        app = build(dev_settings(web_secret_key="the configured key"))
        assert app.config["SECRET_KEY"] == "the configured key"

    def test_a_missing_key_is_generated(self, no_config_file: Any) -> None:
        """A developer with a scratch store wants a dashboard, not a configuration error."""
        app = build(dev_settings())
        assert len(app.config["SECRET_KEY"]) >= SECRET_KEY_LENGTH

    def test_a_missing_key_logs_a_warning(
        self,
        no_config_file: Any,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        """The warning names the variable to set, because the failure is silent otherwise."""
        with caplog.at_level(logging.WARNING):
            build(dev_settings())
        assert "SODBREAK_WEB_SECRET_KEY" in caplog.text

    def test_a_blank_key_is_generated(self, no_config_file: Any) -> None:
        """An empty value reaches here as an empty SecretStr rather than as None.

        Flask reads an empty key as no key, so every page carrying a form answers 500. The
        message names the wrong cause, and `${SODBREAK_WEB_SECRET_KEY:-}` in a compose file
        produces exactly this. The local stack found it.
        """
        app = build(dev_settings(web_secret_key=""))
        assert len(app.config["SECRET_KEY"]) >= SECRET_KEY_LENGTH

    def test_a_blank_key_renders_a_form(self, no_config_file: Any) -> None:
        """This is the failure a person sees. The dashboard carries the promotion form."""
        app = build(dev_settings(storage={"backend": "memory"}, web_secret_key=""))
        assert app.test_client().get("/").status_code == 200

    def test_two_generated_keys_differ(self, no_config_file: Any) -> None:
        """A fixed fallback key would be worse than no key at all."""
        first = build(dev_settings()).config["SECRET_KEY"]
        assert first != build(dev_settings()).config["SECRET_KEY"]

    def test_the_key_never_reaches_a_page(self, no_config_file: Any) -> None:
        """A session key in the markup would hand out every session."""
        app = build(dev_settings(web_secret_key="a-very-distinctive-key"))
        assert "a-very-distinctive-key" not in app.test_client().get("/").text

    def test_the_session_cookie_is_http_only_and_same_site(self, app: Flask) -> None:
        """A script cannot read the cookie, and a cross site post does not carry it."""
        assert app.config["SESSION_COOKIE_HTTPONLY"] is True
        assert app.config["SESSION_COOKIE_SAMESITE"] == "Lax"

    def test_the_cookie_is_secure_once_a_real_login_exists(self, no_config_file: Any) -> None:
        """Plain HTTP serves the dev shell, and a real provider means a real host with TLS."""
        assert build(dev_settings()).config["SESSION_COOKIE_SECURE"] is False
        real = Settings(auth={"issuer": "https://login.example.com", "client_id": "x"})
        assert build(real).config["SESSION_COOKIE_SECURE"] is True
        forced = Settings(web={"secure_cookies": False}, auth=real.auth)
        assert build(forced).config["SESSION_COOKIE_SECURE"] is False

    def test_the_session_lifetime_follows_the_settings(self, no_config_file: Any) -> None:
        app = build(dev_settings(auth={**DEV, "session_hours": 3}))
        assert app.config["PERMANENT_SESSION_LIFETIME"].total_seconds() == 3 * 3600


class TestRegistration:
    def test_both_halves_answer(self, app: Flask) -> None:
        """One application holds the pages and the API, so one process serves both."""
        client = app.test_client()
        assert client.get("/").status_code == 200
        assert client.get(f"{PREFIX}/health").status_code == 200

    def test_the_api_blueprints_carry_a_prefixed_name(self, app: Flask) -> None:
        """Pages and endpoints share one namespace, so the API names cannot collide."""
        names = set(app.blueprints)
        assert "api-targets" in names
        assert "targets" in names

    def test_the_api_routes_sit_under_the_prefix(self, no_config_file: Any) -> None:
        """A changed prefix must move every endpoint, not only the document."""
        app = build(dev_settings(web={"api_prefix": "/v2"}, web_secret_key="a key"))
        assert app.test_client().get("/v2/health").status_code == 200
        assert app.test_client().get(f"{PREFIX}/health").status_code == 404

    def test_the_stylesheet_is_served(self, app: Flask) -> None:
        """No bundler runs, so the one stylesheet is the whole front end build."""
        assert app.test_client().get("/static/sodbreak.css").status_code == 200


class TestErrorResponses:
    def test_a_page_404_renders_html(self, app: Flask) -> None:
        """A person keeps the navigation rather than reading a Werkzeug default."""
        response = app.test_client().get("/no/such/page")
        assert response.status_code == 404
        assert "<html" in response.text

    def test_an_api_404_stays_json(self, app: Flask) -> None:
        """This is the defect the path check fixes. A client must not read markup."""
        response = app.test_client().get(f"{PREFIX}/projects/sodbreak/cycles/nope")
        assert response.status_code == 404
        assert response.mimetype == "application/json"
        body = response.get_json()
        assert body is not None
        assert "no cycle" in body["message"]

    def test_an_unknown_api_path_stays_json(self, app: Flask) -> None:
        """A typed URL reaches the Flask 404, not a flask-smorest ``abort``."""
        response = app.test_client().get(f"{PREFIX}/no/such/endpoint")
        assert response.status_code == 404
        assert response.mimetype == "application/json"

    def test_an_api_405_stays_json(self, app: Flask) -> None:
        """Every write to the API is a 405, and a client reads the reason."""
        response = app.test_client().post(f"{PREFIX}/health")
        assert response.status_code == 405
        assert response.mimetype == "application/json"

    def test_a_moved_prefix_moves_the_path_check(self, no_config_file: Any) -> None:
        """The check reads the configured prefix rather than a literal string."""
        app = build(dev_settings(web={"api_prefix": "/v2"}, web_secret_key="a key"))
        assert (
            app.test_client().get("/v2/projects/sodbreak/cycles/nope").mimetype
            == "application/json"
        )

    def test_the_error_page_renders_with_a_broken_store(self, no_config_file: Any) -> None:
        """The header context processor runs on an error page too, so it must not raise."""

        class Broken(MemoryRecordStore):
            """A store that fails every query."""

            def query_status(self, *args: Any, **kwargs: Any) -> Any:
                """Fail.

                :raises RuntimeError: Always.
                """
                raise RuntimeError("the table is gone")

        app = build(records=Broken())
        response = app.test_client().get("/no/such/page")
        assert response.status_code == 404
        assert "<html" in response.text
