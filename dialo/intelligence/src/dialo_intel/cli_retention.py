"""`dialo retention`: run data retention now, or with --dry-run list what it would delete (nothing is deleted).

  python -m dialo_intel.cli retention --dry-run

It uses the limits and legal holds set on Settings → Data retention, and deletes nothing while every limit is off.
"""
from __future__ import annotations

import argparse

from dialo_intel.retention import LABELS
from dialo_intel.retention_job import Preview


def preview_lines(preview: Preview) -> list[str]:
    """One line per meeting part that would be deleted: when the meeting ended, its id, title and what goes."""
    lines = [f"{c.ended:%Y-%m-%d}  meeting {c.meeting_id:<8} {LABELS[c.kind]:<32} {c.title or '(untitled)'}"
             for c in preview.candidates]
    footer = f"{len(preview.candidates)} to delete"
    if preview.unreadable:
        footer += f"; {preview.unreadable} account(s) couldn't be read, so their meetings aren't listed"
    return [*lines, footer]


def cmd_retention(args: argparse.Namespace) -> int:
    from dialo_intel.cli import _settings, build_accounts, build_service
    from dialo_intel.retention_job import build_job
    from dialo_intel.web import create_app

    settings = _settings(args)
    service, accounts = build_service(settings), build_accounts(settings)
    create_app(service, accounts, settings)          # every store's forget step, as the server deletes
    job = build_job(service, accounts, settings)
    if not job.store.limits().on:
        print("Every retention limit is off: nothing is ever deleted. Set them on Settings → Data retention.")
        return 0
    if args.dry_run:
        for line in preview_lines(job.preview()):
            print(line)
        return 0
    result = job.run(actor="dialo retention")
    if result.busy:
        print("A retention run is already running. Try again in a few minutes.")
        return 1
    print(", ".join(f"{LABELS[k]}: {n}" for k, n in result.deleted.items()) + f"; {result.failed} failed")
    return 0 if result.failed == 0 else 1


def add_parser(sub) -> None:
    p = sub.add_parser("retention", help="delete what is past the data retention limits (--dry-run lists it)")
    p.add_argument("--dry-run", action="store_true", help="list what would be deleted, delete nothing")
    p.set_defaults(func=cmd_retention)
