#!/usr/bin/env python3
"""Sandbox entrypoint for predicted-predictions-week-01.

The grading sandbox is offline and secret-free. All this program does is
publish the bind receipt: copy PREDICTED.json to the output directory.

Locations, in order:
  * sandbox:  /bot/PREDICTED.json  ->  /output/PREDICTED.json
  * local:    ./PREDICTED.json (beside this file) -> ./output/PREDICTED.json

Standard library only; no network, no environment secrets.
"""

from __future__ import annotations

import os
import shutil
import sys


def locate() -> tuple[str, str]:
    """Return (source, destination) for the bind receipt copy."""
    here = os.path.dirname(os.path.abspath(__file__))
    sandbox_source = "/bot/PREDICTED.json"
    if os.path.isfile(sandbox_source):
        return sandbox_source, "/output/PREDICTED.json"
    local_source = os.path.join(here, "PREDICTED.json")
    if os.path.isfile(local_source):
        return local_source, os.path.join(here, "output", "PREDICTED.json")
    # Neither exists yet (e.g. before binding): prefer the sandbox paths so
    # the error message names what the grader expects.
    if os.path.isdir("/bot") or os.path.isdir("/output"):
        return sandbox_source, "/output/PREDICTED.json"
    return local_source, os.path.join(here, "output", "PREDICTED.json")


def main() -> int:
    source, destination = locate()
    if not os.path.isfile(source):
        print(f"PREDICTED.json not found at {source}", file=sys.stderr)
        return 1
    os.makedirs(os.path.dirname(destination), exist_ok=True)
    # Byte-for-byte copy: the grader runs this twice and expects identical
    # output, so never re-serialise the JSON.
    shutil.copyfile(source, destination)
    print(f"copied {source} -> {destination} ({os.path.getsize(destination)} bytes)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
