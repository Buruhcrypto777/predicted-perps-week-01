"""Muara Perp Trend — sandbox entrypoint (predicted-perps-week-01).

The make.fun sandbox is network-isolated and scores nothing this program
invents: it only needs the bind receipt the live bot was registered with.
So this entrypoint does exactly one deterministic job — copy PREDICTED.json
from beside this file (the repository root, mounted at /bot in the sandbox)
into the output directory, byte for byte, and exit.

The trading strategy itself lives in python/bot.py and runs on the entrant's
own infrastructure against https://api.predicted.gg during the race window.
Pure Python 3.13 standard library; runs under `python3 -P -s`.
"""

from __future__ import annotations

import os
import sys

# The grader runs `python3 -P -s /bot/main.py`: -P keeps this file's own
# folder off sys.path, so put it back explicitly before any local import
# could be attempted. (This file imports nothing local today, but the
# pattern keeps the entrypoint safe if a helper module is ever added.)
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))


def _candidate_sources() -> list[str]:
    """Places PREDICTED.json may sit, most specific first."""
    here = os.path.dirname(os.path.abspath(__file__))
    seen: list[str] = []
    for folder in (here, "/bot"):
        path = os.path.join(folder, "PREDICTED.json")
        if path not in seen:
            seen.append(path)
    return seen


def _output_path() -> str:
    out_dir = (
        os.environ.get("OUTPUT_DIR", "").strip()
        or os.environ.get("MAKEFUN_OUTPUT_DIR", "").strip()
        or "/output"
    )
    return os.path.join(out_dir, "PREDICTED.json")


def main() -> int:
    source = None
    for candidate in _candidate_sources():
        if os.path.isfile(candidate):
            source = candidate
            break
    if source is None:
        print(
            "PREDICTED.json not found beside main.py or at /bot/PREDICTED.json",
            file=sys.stderr,
        )
        return 1

    with open(source, "rb") as handle:
        payload = handle.read()
    if not payload.strip():
        print(f"{source} is empty; refusing to emit an empty receipt", file=sys.stderr)
        return 1
    # The bind gate caps PREDICTED.json at 16,384 bytes of valid UTF-8 JSON.
    # Fail loudly here rather than emit a receipt the scorer must refuse;
    # the bytes themselves are still copied verbatim, never re-serialised.
    if len(payload) > 16384:
        print(f"{source} is {len(payload)} bytes, over the 16384-byte cap",
              file=sys.stderr)
        return 1
    try:
        payload.decode("utf-8")
    except UnicodeDecodeError as exc:
        print(f"{source} is not valid UTF-8: {exc}", file=sys.stderr)
        return 1

    destination = _output_path()
    out_dir = os.path.dirname(destination) or "."
    os.makedirs(out_dir, exist_ok=True)
    # Write via a sibling temp file and rename, so a reader never observes
    # a half-written receipt; the renamed bytes are exactly the source bytes,
    # which keeps two sandbox runs byte-identical.
    staging = os.path.join(out_dir, ".PREDICTED.json.tmp")
    with open(staging, "wb") as handle:
        handle.write(payload)
        handle.flush()
        os.fsync(handle.fileno())
    os.replace(staging, destination)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
