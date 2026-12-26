"""
Is this release really ours? Shared by every updater (#100, #101, #102).

Each GitHub release carries ``release.json``, which names the version, the
server image's digest and the SHA-256 of every downloadable file, and
``release.json.sig``, an Ed25519 signature of those exact bytes. Anything not
named in a manifest that verifies here must not be installed.

Standard library plus ``cryptography`` only, and nothing from the app:
``scripts/update.sh`` pipes this file into the *running* container's Python,
whose version may predate it.

The private key is the repository's RELEASE_SIGNING_KEY secret
(tools/release/README.md). To rotate it, ship a release that lists both keys
here, signed with the old one, before signing with the new one.
"""
from __future__ import annotations

import base64
import json
import re
import sys

PUBLIC_KEYS = (
    "ChzLl+ijAlyXWGQ2se0Xuls1EAK6FBQUACykx4SU/1E=",
)

# What an updater must be able to do to install this release. Raise it, with
# UPDATER in scripts/update.sh, when a release needs newer compose files or a
# newer script: older ones then say so and stop. The
# Windows updater (tools/windows/updater.py) has one too, and stops likewise.
UPDATER = 1

_VERSION = re.compile(r"\d{1,5}\.\d{1,5}\.\d{1,5}")
_IMAGE = re.compile(r"[a-z0-9.-]+(:\d+)?/[a-z0-9./_-]+(:[A-Za-z0-9._-]+)?@sha256:[0-9a-f]{64}")
_FILE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]*")
_SHA256 = re.compile(r"[0-9a-f]{64}")


class Untrusted(Exception):
    """The manifest is not signed by us, or doesn't say what it should."""


def verify(manifest: bytes, signature: str, keys=PUBLIC_KEYS) -> dict:
    """The manifest's contents, once its signature and every field check out."""
    from cryptography.exceptions import InvalidSignature
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey

    try:
        raw = base64.b64decode(signature.strip(), validate=True)
    except ValueError:
        raise Untrusted("the signature is not readable") from None
    for key in keys:
        try:
            Ed25519PublicKey.from_public_bytes(base64.b64decode(key)).verify(raw, manifest)
            break
        except InvalidSignature:
            continue
    else:
        raise Untrusted("the signature does not match")
    return _checked(json.loads(manifest))


def _checked(release: dict) -> dict:
    """
    Signed, but still checked: these values reach a shell, so each must be
    exactly the shape it claims.
    """
    def require(name: str, value, pattern) -> None:
        if not isinstance(value, str) or not pattern.fullmatch(value):
            raise Untrusted(f"unexpected {name}: {value!r}")

    require("version", release.get("version"), _VERSION)
    require("image", release.get("image"), _IMAGE)
    require("guacd", release.get("guacd"), _IMAGE)
    for name in ("published", "updater"):
        if type(release.get(name)) is not int:
            raise Untrusted(f"unexpected {name}: {release.get(name)!r}")
    for name, entry in release.get("files", {}).items():
        require("file name", name, _FILE)
        require("checksum", entry.get("sha256"), _SHA256)
        if type(entry.get("size")) is not int:
            raise Untrusted(f"unexpected size of {name}")
    return release


def newer(candidate: str, current: str) -> bool:
    """Whether ``candidate`` is later. Never install anything that isn't."""
    return tuple(map(int, candidate.split("."))) > tuple(map(int, current.split(".")))


def main(argv: list[str]) -> int:
    """
    ``MANIFEST_B64 SIGNATURE UPDATER [KEY]``: print the verified fields as
    ``name=value`` lines for a shell, or say why not and exit 1. UPDATER is what
    the caller can do. KEY replaces the built-in ones, for tests.

    Newer and older copies of scripts/update.sh both call this: keep the
    arguments and the output lines as they are.
    """
    try:
        release = verify(base64.b64decode(argv[0]), argv[1], argv[3:4] or PUBLIC_KEYS)
        if release["updater"] > int(argv[2]):
            raise Untrusted("this release needs a newer update script; run git pull first")
    except (Untrusted, ValueError) as exc:
        print(f"refused: {exc}", file=sys.stderr)
        return 1
    for name in ("version", "image", "guacd", "published"):
        print(f"{name}={release[name]}")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
