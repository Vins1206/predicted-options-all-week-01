"""Sandbox entrypoint for predicted-options-all-week-01 (Python 3.13, stdlib only).

The make.fun sandbox is network-isolated and takes no secrets. All this
program does is copy the bind-by-receipt file PREDICTED.json from the
repository root to /output/PREDICTED.json, byte for byte. The live options
bot that races on predicted.gg is bot.py in this repository; it runs on the
entrant's own infrastructure, never in the sandbox.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
import sys


def find_bind_file(bot_dir: Path) -> Path:
    """Locate PREDICTED.json in the sandbox mount, else beside this file."""
    candidate = bot_dir / "PREDICTED.json"
    if candidate.is_file():
        return candidate
    return Path(__file__).resolve().parent / "PREDICTED.json"


def main() -> int:
    bot_dir = Path(os.environ.get("MAKEFUN_BOT_DIR", "/bot"))
    output_dir = Path(os.environ.get("MAKEFUN_OUTPUT_DIR", "/output"))
    src = find_bind_file(bot_dir)
    try:
        payload = src.read_bytes()
    except OSError as exc:
        print(f"PREDICTED.json could not be read from {src}: {exc}", file=sys.stderr)
        return 1
    # Fail loudly on a corrupt bind file instead of copying garbage into the
    # scored output: it must be UTF-8 JSON holding handle, order and receipt.
    try:
        doc = json.loads(payload.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        print(f"PREDICTED.json is not valid UTF-8 JSON: {exc}", file=sys.stderr)
        return 1
    if not isinstance(doc, dict) or not all(
        isinstance(doc.get(key), (str, dict)) for key in ("handle", "order", "receipt")
    ):
        print("PREDICTED.json must hold handle, order and receipt", file=sys.stderr)
        return 1
    output_dir.mkdir(parents=True, exist_ok=True)
    dst = output_dir / "PREDICTED.json"
    # Write-then-rename so a reader never sees a half-written bind file, and
    # copy the original bytes untouched: the receipt signature covers them.
    tmp = output_dir / ".PREDICTED.json.tmp"
    try:
        tmp.write_bytes(payload)
        os.replace(tmp, dst)
    except OSError as exc:
        print(f"PREDICTED.json could not be written to {dst}: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
