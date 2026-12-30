#!/usr/bin/env python3
"""Sign a release of the installed parts. Run on the owner's machine only.

    release.py keygen                 make the key pair (refuses to overwrite)
    release.py build --out DIR        write the two files to attach to the release

The key files have vwsign's layout and format (~/.vwsign/setup/release.key, a
base64 Ed25519 seed), so `vwsign keygen setup` serves as well.
"""

from __future__ import annotations

import argparse
import base64
import hashlib
import json
import os
import sys
from pathlib import Path

sys.dont_write_bytecode = True
HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
sys.path[:0] = [str(HERE), str(ROOT / "report")]

import vwreport
import vwupdate

DEFAULT_KEY = Path.home() / ".vwsign" / "setup" / "release.key"


def public_of(seed: bytes) -> str:
    return base64.b64encode(vwreport.ed25519_public(seed)).decode()


def cmd_keygen(args) -> int:
    key = Path(args.key)
    key.parent.mkdir(parents=True, exist_ok=True)
    seed = os.urandom(32)
    fd = os.open(key, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "wb") as f:
        f.write(base64.b64encode(seed) + b"\n")
    key.with_suffix(".pub").write_text(public_of(seed) + "\n")
    print(f"Private key: {key} (keep a copy offline; never commit it)")
    print(
        f'Put this in update/vwupdate.py:\nPUBLIC_KEYS: tuple = ("{public_of(seed)}",)'
    )
    return 0


def build(seed: bytes, out: Path) -> str:
    sources = {
        "vwupdate.py": HERE / "vwupdate.py",
        "vwreport.py": ROOT / "report" / "vwreport.py",
        "update.sh.tmpl": ROOT / "cron" / "update.sh.tmpl",
    }
    bundle = json.dumps(
        {"files": {n: p.read_text(encoding="utf-8") for n, p in sources.items()}}
    ).encode()
    sha = hashlib.sha256(bundle).hexdigest()
    version = vwupdate.VERSION
    sig = vwreport.ed25519_sign(
        seed, vwupdate.release_string(version, len(bundle), sha)
    )
    out.mkdir(parents=True, exist_ok=True)
    (out / vwupdate.BUNDLE_NAME).write_bytes(bundle)
    (out / vwupdate.MANIFEST_NAME).write_text(
        json.dumps(
            {
                "version": version,
                "size": len(bundle),
                "sha256": sha,
                "signature": base64.b64encode(sig).decode(),
            },
            indent=1,
        )
    )
    return version


def cmd_build(args) -> int:
    seed = base64.b64decode(Path(args.key).read_text().strip())
    if len(seed) != 32:
        print("Not a release key.", file=sys.stderr)
        return 1
    if public_of(seed) not in vwupdate.PUBLIC_KEYS:
        print(
            "This key is not in PUBLIC_KEYS in update/vwupdate.py: no machine "
            "would accept the release.",
            file=sys.stderr,
        )
        return 1
    out = Path(args.out)
    version = build(seed, out)
    print(f"Signed setup {version}. Publish it with:")
    print(
        f"  gh release create v{version} {out / vwupdate.MANIFEST_NAME} "
        f"{out / vwupdate.BUNDLE_NAME} --title v{version} --latest"
    )
    return 0


def main() -> int:
    p = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    sub = p.add_subparsers(dest="cmd", required=True)
    for name, fn in (("keygen", cmd_keygen), ("build", cmd_build)):
        s = sub.add_parser(name)
        s.add_argument("--key", default=str(DEFAULT_KEY), help="private key file")
        s.set_defaults(fn=fn)
        if name == "build":
            s.add_argument("--out", required=True, help="directory for the two files")
    args = p.parse_args()
    return args.fn(args)


if __name__ == "__main__":
    sys.exit(main())
