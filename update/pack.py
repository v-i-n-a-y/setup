#!/usr/bin/env python3
"""Pack the installed parts into the one file that is signed and uploaded.

    pack.py --out DIR

Signing is done with vwsign and publishing on the licence server's admin
pages; this prints both steps. It holds no key.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

sys.dont_write_bytecode = True
HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
sys.path.insert(0, str(HERE))

import vwupdate


def bundle(root: Path = ROOT) -> bytes:
    sources = {
        "vwupdate.py": root / "update" / "vwupdate.py",
        "vwreport.py": root / "report" / "vwreport.py",
        "update.sh.tmpl": root / "cron" / "update.sh.tmpl",
    }
    return json.dumps(
        {"files": {n: p.read_text(encoding="utf-8") for n, p in sources.items()}}
    ).encode()


def main() -> int:
    p = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    p.add_argument("--out", required=True, help="directory for the file")
    args = p.parse_args()
    if not vwupdate.PUBLIC_KEYS:
        print(
            "PUBLIC_KEYS in update/vwupdate.py is empty: no machine would accept "
            "the release.",
            file=sys.stderr,
        )
        return 1
    version = vwupdate.VERSION
    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    packed = out / f"setup-update-{version}.bundle"
    packed.write_bytes(bundle())
    print(f"Packed setup {version} as {packed}\n")
    print("Sign it:")
    print(
        f"  vwsign sign --product setup --version {version} "
        f"--channel stable --target any {packed}"
    )
    print("Then upload it under Releases on the licence admin pages:")
    print(f"  product setup, version {version}, channel stable, target any,")
    print("  the signature line vwsign printed, and the file above.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
