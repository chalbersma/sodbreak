"""Cover the vendored browser assets and their pins.

`web-assets.toml` names a version and a digest. `src/sodbreak/web/static/htmx.min.js` holds
the bytes. Nothing imports either one, so no other test reads them.

These tests tie the three places the pin lives together. A person can replace the vendored
file, or bump the version and forget the digest, with a one line edit and no visible failure.
The whole point of pinning is that such an edit stops the build instead.

The digest is byte for byte what upstream published, so anybody can reproduce it from the
release URL. That is why `.pre-commit-config.yaml` keeps the whitespace hooks off the path. A
hook that appends one newline would change the digest and break the claim.
"""

from __future__ import annotations

import hashlib
import tomllib
from pathlib import Path

import pytest

from sodbreak.config import Settings

#: The repository root. The pin file and the static directory both sit against it.
ROOT = Path(__file__).resolve().parent.parent

#: The pin file.
ASSETS = ROOT / "web-assets.toml"

#: Every asset the pin file names. One today. The tests read the table rather than the name,
#: so a second entry needs no new test.
ASSET_NAMES = ("htmx",)


@pytest.fixture(scope="module")
def pins() -> dict[str, dict[str, str]]:
    """Read every pin.

    :returns: The parsed pin file.
    """
    with ASSETS.open("rb") as handle:
        return tomllib.load(handle)


@pytest.fixture(scope="module")
def htmx(pins: dict[str, dict[str, str]]) -> dict[str, str]:
    """Read the htmx pin alone.

    :param pins: Every pin.
    :returns: The htmx pin.
    """
    return pins["htmx"]


class TestThePinFile:
    """The pin is the record. A missing field makes the vendoring command fail at runtime."""

    def test_every_asset_has_a_pin(self, pins: dict[str, dict[str, str]]) -> None:
        assert set(pins) == set(ASSET_NAMES)

    @pytest.mark.parametrize("field", ["version", "url", "path", "sha256", "integrity"])
    @pytest.mark.parametrize("name", ASSET_NAMES)
    def test_the_pin_names_every_field(
        self, pins: dict[str, dict[str, str]], name: str, field: str
    ) -> None:
        assert pins[name][field]

    @pytest.mark.parametrize("name", ASSET_NAMES)
    def test_the_url_carries_the_version_placeholder(
        self, pins: dict[str, dict[str, str]], name: str
    ) -> None:
        """A hardcoded version in the URL would fetch the old file after a bump."""
        assert "{version}" in pins[name]["url"]

    @pytest.mark.parametrize("name", ASSET_NAMES)
    def test_the_path_lands_in_the_package(
        self, pins: dict[str, dict[str, str]], name: str
    ) -> None:
        """A file outside the package does not ship in the wheel, so a container loses it."""
        assert pins[name]["path"].startswith("src/sodbreak/web/static/")

    @pytest.mark.parametrize("name", ASSET_NAMES)
    def test_the_integrity_value_names_its_algorithm(
        self, pins: dict[str, dict[str, str]], name: str
    ) -> None:
        """A browser reads the prefix. A bare hash fails the check rather than skipping it."""
        assert pins[name]["integrity"].startswith("sha384-")


class TestTheVendoredFile:
    """The committed bytes are the thing a browser runs, so they get checked directly."""

    @pytest.mark.parametrize("name", ASSET_NAMES)
    def test_the_file_is_committed(self, pins: dict[str, dict[str, str]], name: str) -> None:
        """A fresh clone serves the asset with no fetch, so the file is in git."""
        assert (ROOT / pins[name]["path"]).is_file()

    @pytest.mark.parametrize("name", ASSET_NAMES)
    def test_the_digest_matches_the_pin(self, pins: dict[str, dict[str, str]], name: str) -> None:
        """This is the test the whole pattern exists for. A swapped file fails here."""
        payload = (ROOT / pins[name]["path"]).read_bytes()
        assert hashlib.sha256(payload).hexdigest() == pins[name]["sha256"]

    def test_the_file_names_the_pinned_version(self, htmx: dict[str, str]) -> None:
        """The build writes its own version string, so the bytes confirm the pin."""
        payload = (ROOT / htmx["path"]).read_bytes()
        assert htmx["version"].encode() in payload

    def test_the_build_is_htmx_two(self, htmx: dict[str, str]) -> None:
        """The templates use the htmx 2 attribute set, and htmx 4 ships a compat shim."""
        assert htmx["version"].startswith("2.")

    def test_the_file_carries_no_trailing_newline(self, htmx: dict[str, str]) -> None:
        """Upstream ships none. A whitespace hook that added one would break the digest."""
        assert not (ROOT / htmx["path"]).read_bytes().endswith(b"\n")


class TestTheDefault:
    """A default nobody has to set is the point of vendoring the file."""

    def test_the_default_url_serves_the_vendored_file(self) -> None:
        assert Settings().web.htmx_url == "/static/htmx.min.js"

    def test_the_default_url_resolves_to_the_pinned_path(self, htmx: dict[str, str]) -> None:
        """The route serves ``web/static``, so the pin and the URL name one file."""
        served = Path(htmx["path"]).name
        assert Settings().web.htmx_url.endswith(f"/{served}")

    def test_the_default_asks_for_no_integrity_check(self) -> None:
        """A same origin file needs none. The template omits the attribute when it is empty."""
        assert Settings().web.htmx_integrity == ""


class TestTheHooksSkipTheFile:
    """A formatting hook would rewrite the bytes the digest test asserts."""

    @pytest.mark.parametrize("hook", ["end-of-file-fixer", "trailing-whitespace"])
    def test_the_whitespace_hooks_exclude_the_asset(self, hook: str) -> None:
        config = (ROOT / ".pre-commit-config.yaml").read_text(encoding="utf-8")
        block = config.split(f"- id: {hook}")[1].split("- id:")[0]
        assert "static/htmx" in block
