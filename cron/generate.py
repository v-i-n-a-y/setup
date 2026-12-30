#!/usr/bin/env python3
"""Render update.sh from update.sh.tmpl + commands.json.

Prompts y/N for each command available on the current OS, then substitutes
the selected commands into the template. install.sh moves the result into
~/.local/bin.
"""

from __future__ import annotations

import json
import platform
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent
TEMPLATE = ROOT / "update.sh.tmpl"
COMMANDS = ROOT / "commands.json"
OUTPUT = ROOT / "update.sh"
STEPS = ROOT / "steps.json"

sys.dont_write_bytecode = True
sys.path.insert(0, str(ROOT.parent / "update"))

from vwupdate import render


def main() -> int:
    system = platform.system().lower()
    if system not in {"linux", "darwin"}:
        print(f"Unsupported OS: {system}", file=sys.stderr)
        return 1

    commands = json.loads(COMMANDS.read_text())
    available = commands.get(system, [])
    if not available:
        print(f"No commands defined for {system} in commands.json", file=sys.stderr)
        return 1

    print(f"{system.capitalize()} detected. Pick commands to include:")
    selected: list[dict] = []
    for entry in available:
        choice = (
            input(f"  include '{entry['description']}: {entry['command']}'? (y/N) ")
            .strip()
            .lower()
        )
        if choice == "y":
            # The name is shown to whoever watches the run; the server caps it at 100.
            selected.append(
                {"command": entry["command"], "name": entry["description"][:100]}
            )

    if not selected:
        print("No commands selected; aborting.", file=sys.stderr)
        return 1

    OUTPUT.write_text(render(TEMPLATE.read_text(encoding="utf-8"), selected), "utf-8")
    STEPS.write_text(json.dumps(selected), "utf-8")
    OUTPUT.chmod(0o755)
    print(f"Wrote {OUTPUT}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
