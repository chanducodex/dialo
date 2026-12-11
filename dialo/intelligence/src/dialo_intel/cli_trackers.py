"""`dialo trackers-backfill`: scan every analysed meeting's transcript for the enabled trackers.

  python -m dialo_intel.cli trackers-backfill              (phrases only: no AI calls)
  python -m dialo_intel.cli trackers-backfill --concepts   (also the AI's concept checks: one or more calls per meeting)

Each meeting's transcript is read as the person who recorded it, so a meeting deleted from the engine, or recorded by
an account nobody in Dialo holds any more, is skipped and counted. Nobody is alerted about past meetings.
"""
from __future__ import annotations

import argparse

from dialo_intel.tracker_scan import backfill
from dialo_intel.trackers_store import TrackerStore


def cmd_trackers_backfill(args: argparse.Namespace) -> int:
    from dialo_intel import cli

    settings = cli._settings(args)
    store = TrackerStore(settings.data_dir / "dialo.db")
    if not store.enabled():
        print("No trackers are switched on: add one on Settings, Trackers first.")
        return 0
    service = cli.build_service(settings)
    counts = backfill(service, cli.build_accounts(settings), store, llm=service.llm if args.concepts else None)
    print(f"{counts.scanned} meeting(s) scanned, {counts.with_hits} with a tracker, {counts.hits} hit(s); "
          f"{counts.skipped} skipped (transcript couldn't be read)")
    return 0


def add_parser(sub) -> None:
    p = sub.add_parser("trackers-backfill", help="scan past meetings' transcripts for the enabled trackers")
    p.add_argument("--concepts", action="store_true", help="also run the AI's concept checks (costs AI calls)")
    p.set_defaults(func=cmd_trackers_backfill)
