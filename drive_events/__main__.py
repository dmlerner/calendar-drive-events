"""CLI entry point for calendar-drive-events."""

from __future__ import annotations

import argparse
import logging
import sys
from pathlib import Path

from .config import Config
from .sync import format_action, run_sync


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="drive_events",
        description="Sync traffic-aware drive-time events onto Google Calendar.",
    )
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument(
        "--dry-run",
        action="store_true",
        help="Plan and print actions without writing to Google Calendar (default).",
    )
    mode.add_argument(
        "--apply",
        action="store_true",
        help="Apply planned create/patch/delete actions to Google Calendar.",
    )
    parser.add_argument(
        "--config",
        type=Path,
        default=None,
        help="Path to optional config.json override.",
    )
    parser.add_argument(
        "-v",
        "--verbose",
        action="store_true",
        help="Enable debug logging.",
    )
    args = parser.parse_args(argv)

    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )

    config = Config.load(args.config)
    apply = bool(args.apply)
    summary = run_sync(config, apply=apply)

    mode_label = "APPLY" if apply else "DRY-RUN"
    print(
        f"=== calendar-drive-events ({mode_label}) | "
        f"create={summary.created} patch={summary.patched} "
        f"delete={summary.deleted} skip={summary.skipped} ==="
    )
    for action in summary.plan.actions:
        print("  " + format_action(action, tz_name=config.timezone))
    return 0


if __name__ == "__main__":
    sys.exit(main())
