#!/usr/bin/env python3
"""Fetch one pinned browser asset and verify its digest.

``web-assets.toml`` names a version, a URL, a destination, and a SHA-256 digest. This script
reads one entry, downloads it, checks the digest, and writes the file. A mismatch writes
nothing, because a file that is not what the pin says is not the file the tests assert.

This is the vendoring half of the pattern. ``make tools-lock`` does the same job for an OS
tool through mise, and mise cannot do this one. htmx has no mise registry entry, and the npm
backend would put a node runtime in every image that serves a page.

A maintainer runs this, not a developer and not a container. The asset is committed, so a
fresh clone needs no network and no build step.

:var ASSETS_FILE: Where the pins live, relative to the repository root.
:var TIMEOUT: How long one download may take, in seconds.
"""

from __future__ import annotations

import argparse
import hashlib
import sys
import tomllib
import urllib.error
import urllib.request
from base64 import b64encode
from pathlib import Path

#: Where the pins live, relative to the repository root.
ASSETS_FILE = "web-assets.toml"

#: How long one download may take, in seconds.
TIMEOUT = 60.0

EXIT_OK = 0
EXIT_USAGE = 2
EXIT_MISMATCH = 3


def get_argparse(color: bool = False, prog: str = "vendor_assets") -> argparse.ArgumentParser:
    """Build the parser for the vendoring command.

    :param color: Color the help output. Every CLI module in this project carries the
        ``False`` default, because sphinx-argparse calls the builder with its defaults.
    :param prog: The program name that the help output shows.
    :returns: The configured parser.
    """
    parser = argparse.ArgumentParser(
        prog=prog,
        description=(
            "Fetch one browser asset named in web-assets.toml, check its digest, and write "
            "it to the path the pin names. Commit the result."
        ),
        color=color,
    )
    parser.add_argument(
        "asset",
        help="Which pin to fetch. The table name in web-assets.toml, such as htmx.",
    )
    parser.add_argument(
        "--root",
        type=Path,
        default=Path(__file__).resolve().parent.parent,
        help="The repository root. Every path in the pin resolves against it.",
    )
    parser.add_argument(
        "--check",
        action="store_true",
        help=(
            "Hash the committed file and report whether it matches. Downloads nothing and "
            "writes nothing. The test suite checks the same thing."
        ),
    )
    return parser


def digests(payload: bytes) -> tuple[str, str]:
    """Return both digests of one payload.

    :param payload: The file contents.
    :returns: The hex SHA-256, and the SHA-384 in subresource integrity form.
    """
    sha384 = b64encode(hashlib.sha384(payload).digest()).decode("ascii")
    return hashlib.sha256(payload).hexdigest(), f"sha384-{sha384}"


def load_pin(root: Path, asset: str) -> dict[str, str]:
    """Read one pin out of the assets file.

    :param root: The repository root.
    :param asset: The table name.
    :raises KeyError: No table of that name exists.
    :returns: The pin.
    """
    with (root / ASSETS_FILE).open("rb") as handle:
        pins = tomllib.load(handle)
    return pins[asset]


def main() -> int:
    """Fetch one asset, or check the one already committed.

    :returns: A process exit code. 3 means the digest did not match, which is the one
        failure worth its own code. A build step can then tell it from a usage error.
    """
    args = get_argparse(color=True).parse_args()
    try:
        pin = load_pin(args.root, args.asset)
    except FileNotFoundError:
        print(f"no {ASSETS_FILE} under {args.root}.", file=sys.stderr)
        return EXIT_USAGE
    except KeyError:
        print(f"no pin named {args.asset!r} in {ASSETS_FILE}.", file=sys.stderr)
        return EXIT_USAGE

    target = args.root / pin["path"]
    if args.check:
        if not target.exists():
            print(f"{pin['path']} is missing. Run make vendor-{args.asset}.", file=sys.stderr)
            return EXIT_MISMATCH
        payload = target.read_bytes()
    else:
        url = pin["url"].format(version=pin["version"])
        print(f"fetching {args.asset} {pin['version']} from {url}")
        try:
            with urllib.request.urlopen(url, timeout=TIMEOUT) as response:
                payload = response.read()
        except (urllib.error.URLError, TimeoutError) as exc:
            print(f"could not fetch {url}: {exc}", file=sys.stderr)
            return EXIT_USAGE

    found, integrity = digests(payload)
    if found != pin["sha256"]:
        print(
            f"digest mismatch for {args.asset} {pin['version']}.\n"
            f"  the pin says {pin['sha256']}\n"
            f"  the file is  {found}\n"
            f"Nothing was written. Either the pin is stale or the file is not the one "
            f"upstream published.",
            file=sys.stderr,
        )
        return EXIT_MISMATCH

    if args.check:
        print(f"{pin['path']} matches the pin at {pin['version']}.")
        return EXIT_OK

    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(payload)
    print(f"wrote {pin['path']} ({len(payload)} bytes)")
    print(f"  sha256    = {found}")
    print(f"  integrity = {integrity}")
    if integrity != pin.get("integrity"):
        print("  the integrity value above differs from the pin. Update web-assets.toml.")
    print("Commit the file. tests/test_web_assets.py asserts the digest.")
    return EXIT_OK


if __name__ == "__main__":
    raise SystemExit(main())
