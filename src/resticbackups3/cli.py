"""The `rbs3` / `resticbackups3` command line."""

from __future__ import annotations

import argparse
from collections.abc import Sequence

from resticbackups3 import __version__


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="rbs3",
        description="restic + S3-compatible storage: init once, then back up from cron.",
    )
    p.add_argument("--version", action="version", version=f"rbs3 {__version__}")
    return p


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    parser.parse_args(argv)
    parser.print_help()
    return 0
