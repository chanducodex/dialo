"""`dialo send-test-email`: see (or be sent) Dialo's sign-in emails, filled in with a made-up code or link.

  python -m dialo_intel.cli send-test-email --to you@company.test --kind otp|invite|reset|all
  python -m dialo_intel.cli send-test-email --kind all --save ./previews        (writes HTML files, sends nothing)

Sending uses whichever transport is set up (DIALO_MAIL_TRANSPORT) and its credentials from the environment, like the
server does. Saving needs no credentials at all. The code and links in these samples are fictional and work nowhere.
"""
from __future__ import annotations

import argparse
import sys
from dataclasses import replace
from pathlib import Path

from dialo_intel.account_emails import KINDS, MARK_FILE, preview_page, sample_email
from dialo_intel.config import Settings
from dialo_intel.mail_common import MailError, valid_address
from dialo_intel.mailer import load_mail_config, make_mailer


def _kinds(chosen: str) -> tuple[str, ...]:
    return KINDS if chosen == "all" else (chosen,)


PREVIEW_LOGO = "https://preview.invalid/dialo-mark-white.png"      # swapped for the mark itself in saved files


def _save(args: argparse.Namespace, base_url: str) -> int:
    folder = Path(args.save)
    folder.mkdir(parents=True, exist_ok=True)
    for kind in _kinds(args.kind):
        email = sample_email(kind, args.to or "someone@example.test", base_url, PREVIEW_LOGO)
        target = folder / f"{kind}.html"
        target.write_text(preview_page(email, PREVIEW_LOGO if MARK_FILE.exists() else ""), encoding="utf-8")
        print(f"saved {target}")
    return 0


def cmd_send_test_email(args: argparse.Namespace) -> int:
    base_url = Settings.from_env().public_url
    if args.save:
        return _save(args, base_url)
    if not args.to or not valid_address(args.to):
        raise ValueError("Give the address to send the samples to with --to (or use --save to write HTML files).")
    config = load_mail_config()
    if not config.configured:
        raise RuntimeError(f"Mail isn't set up (transport: {config.provider}). Set DIALO_MAIL_TRANSPORT and its "
                           "credentials in the environment, as for the server.")
    mailer, failed = make_mailer(config), 0
    for kind in _kinds(args.kind):
        email = sample_email(kind, args.to, base_url, config.logo_url)
        try:
            mailer.send(replace(email, subject=f"[Sample] {email.subject}"), [args.to])
        except MailError as error:
            print(f"{kind}: not sent: {error}", file=sys.stderr)
            failed += 1
        else:
            print(f"{kind}: sent to {args.to} through {config.provider}")
    return 1 if failed else 0


def add_parser(sub) -> None:
    p = sub.add_parser("send-test-email", help="send (or save as HTML) the sign-in emails with a made-up code or link")
    p.add_argument("--kind", choices=(*KINDS, "all"), required=True)
    p.add_argument("--to", help="who gets the samples")
    p.add_argument("--save", metavar="DIR", help="write <kind>.html files here instead of sending")
    p.set_defaults(func=cmd_send_test_email)
