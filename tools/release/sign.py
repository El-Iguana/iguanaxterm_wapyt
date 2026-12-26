"""
Write a release's signed manifest (services/release_manifest.py). Run by
.github/workflows/release.yml, with the private key in RELEASE_SIGNING_KEY.

    python tools/release/sign.py --image ghcr.io/…@sha256:… --out DIR FILE…

Checks the result against the public key the app ships before writing it, so a
wrong secret fails the release instead of every update.
"""
from __future__ import annotations

import argparse
import base64
import hashlib
import json
import os
import re
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "appcode"))

from services import about, release_manifest  # noqa: E402


def guacd_image() -> str:
    """The guacd that compose.yaml pins."""
    return re.search(r"guacamole/guacd:[\w.]+@sha256:[0-9a-f]{64}",
                     (ROOT / "compose.yaml").read_text(encoding="utf-8")).group(0)


def manifest(image: str, files: list[Path], published: int) -> bytes:
    def entry(path: Path) -> dict:
        with open(path, "rb") as handle:
            return {"sha256": hashlib.file_digest(handle, "sha256").hexdigest(),
                    "size": path.stat().st_size}

    return json.dumps({
        "version": about.VERSION, "published": published, "updater": release_manifest.UPDATER,
        "image": image, "guacd": f"docker.io/{guacd_image()}",
        "files": {path.name: entry(path) for path in files},
    }, indent=1, sort_keys=True).encode()


def sign(data: bytes, pem: bytes) -> str:
    from cryptography.hazmat.primitives.serialization import load_pem_private_key

    return base64.b64encode(load_pem_private_key(pem, None).sign(data)).decode()


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--image", required=True, help="the pushed image, by digest")
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("files", type=Path, nargs="*")
    args = parser.parse_args()
    pem = os.environ.get("RELEASE_SIGNING_KEY", "").strip()
    if not pem:
        sys.exit("RELEASE_SIGNING_KEY is not set (tools/release/README.md)")
    data = manifest(args.image, args.files, int(time.time()))
    signature = sign(data, pem.encode())
    release_manifest.verify(data, signature)
    (args.out / "release.json").write_bytes(data)
    (args.out / "release.json.sig").write_text(signature + "\n", encoding="ascii")
    print(data.decode())
    return 0


if __name__ == "__main__":
    sys.exit(main())
