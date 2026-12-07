"""`dialo` command: serve the web app, analyse one meeting, or print the weekly digest."""
from __future__ import annotations

import argparse
import json
import logging
import sys
from dataclasses import replace
from pathlib import Path
from typing import Callable

from dialo_intel.accounts import Accounts
from dialo_intel.config import Settings
from dialo_intel.digest import build_digest
from dialo_intel.engine_admin import EngineAdmin
from dialo_intel.engine_client import CaptionsSource, EngineClient, EngineError
from dialo_intel.llm import ClaudeCliBackend
from dialo_intel.service import DialoService
from dialo_intel.store import Store
from dialo_intel.users import UserStore

log = logging.getLogger("dialo")
ASK_TIMEOUT_S = 120


def operator_engine(settings: Settings) -> EngineClient:
    """The operator's engine account: the command line, and every meeting from before sign-in."""
    return EngineClient(settings.engine_url, settings.engine_api_key())


def operator_lookup(settings: Settings) -> Callable[[], int | None]:
    """Ask the engine which account the operator key belongs to: None when no operator key is
    configured; raises EngineError when the engine can't answer (so nobody is linked by mistake)."""
    try:
        engine = operator_engine(settings)
    except RuntimeError:
        return lambda: None

    def lookup() -> int:
        account = engine.me().get("user_id")
        if not isinstance(account, int):
            raise EngineError("The meeting engine didn't say which account the operator key belongs to.")
        return account

    return lookup


def build_accounts(settings: Settings) -> Accounts:
    admin = EngineAdmin(settings.engine_admin_url, settings.engine_admin_key())
    return Accounts(UserStore(settings.data_dir / "dialo.db"), admin, settings,
                    engine_factory=lambda key: EngineClient(settings.engine_url, key),
                    operator_account=operator_lookup(settings))


def build_service(settings: Settings) -> DialoService:
    return DialoService(captions=CaptionsSource(settings.docker_bin, settings.bot_container_prefix),
                        llm=ClaudeCliBackend(model=settings.claude_model),
                        ask_llm=ClaudeCliBackend(model=settings.claude_model, timeout_s=ASK_TIMEOUT_S),
                        store=Store(settings.data_dir / "dialo.db"),
                        model_name=f"claude-cli:{settings.claude_model}", hubspot_token=settings.hubspot_token,
                        lookback_h=settings.auto_analyze_lookback_h)


def _settings(args: argparse.Namespace) -> Settings:
    settings = Settings.from_env()
    if getattr(args, "engine_key_file", None):
        settings = replace(settings, engine_key_file=Path(args.engine_key_file))
    if getattr(args, "engine_admin_key_file", None):
        settings = replace(settings, engine_admin_key_file=Path(args.engine_admin_key_file))
    if getattr(args, "data_dir", None):
        settings = replace(settings, data_dir=Path(args.data_dir))
    if getattr(args, "port", None):
        settings = replace(settings, port=args.port)
    return settings


def cmd_analyze(args: argparse.Namespace) -> int:
    settings = _settings(args)
    try:
        stored = build_service(settings).analyze(operator_engine(settings), args.meeting_id)
    except EngineError as error:
        raise RuntimeError(str(error)) from error
    a = stored.analysis
    print(f"Meeting {args.meeting_id} · source {stored.transcript_source} · {stored.model}")
    print(f"Type: {a.meeting_type} · lead score {a.lead_score.score}/100 · sentiment {a.sentiment.overall}")
    print(f"\nSummary: {a.summary}\n")
    for item in a.action_items:
        print(f"- [ ] {item.task} ({item.owner}{', due ' + item.due if item.due else ''})")
    if args.json:
        print(json.dumps(json.loads(stored.model_dump_json()), indent=2))
    return 0


def cmd_digest(args: argparse.Namespace) -> int:
    settings = _settings(args)
    digest = build_digest(Store(settings.data_dir / "dialo.db").all())
    print(f"{digest.meeting_count} meeting(s) analysed in the last 7 days")
    for stored in digest.hottest:
        print(f"  {stored.analysis.lead_score.score:3d}  {stored.meeting.title or stored.meeting.native_id}")
    for risk, count in digest.top_risks:
        print(f"  risk: {risk} ×{count}")
    return 0


def cmd_hubspot_setup(args: argparse.Namespace) -> int:
    results = build_service(_settings(args)).hubspot_setup()
    for r in results:
        print(f"{'ok ' if r.get('ok') else 'ERR'} {r['kind']} {r.get('status', '')}")
    return 0 if all(r.get("ok") for r in results) else 1


def cmd_serve(args: argparse.Namespace) -> int:
    import uvicorn

    from dialo_intel.web import create_app

    settings = _settings(args)
    service, accounts = build_service(settings), build_accounts(settings)
    if service.store.added_owner_column:          # one-time upgrade from before sign-in existed
        try:
            owner = operator_lookup(settings)()
        except EngineError as error:
            raise RuntimeError(f"Start the meeting engine first: {error}") from error
        if owner is not None and service.store.adopt_unowned(owner):
            log.info("older analyses linked to the operator account")
    if accounts.needs_setup():
        accounts.setup_code()
        log.warning("First sign-in: the setup code is in %s", accounts.setup_code_path)
    app = create_app(service, accounts, settings)
    # Dialo listens on this machine only: never trust X-Forwarded-For from a local client
    uvicorn.run(app, host=settings.host, port=settings.port, log_level="info", proxy_headers=False)
    return 0


def main(argv: list[str] | None = None) -> int:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
    parser = argparse.ArgumentParser(prog="dialo", description="Dialo Intelligence")
    parser.add_argument("--engine-key-file")
    parser.add_argument("--engine-admin-key-file")
    parser.add_argument("--data-dir")
    sub = parser.add_subparsers(dest="command", required=True)
    p = sub.add_parser("analyze", help="analyse one meeting by its Dialo meeting id")
    p.add_argument("meeting_id", type=int)
    p.add_argument("--json", action="store_true")
    p.set_defaults(func=cmd_analyze)
    sub.add_parser("digest", help="print the weekly digest").set_defaults(func=cmd_digest)
    sub.add_parser("hubspot-setup", help="create the Dialo deal properties in HubSpot (once)").set_defaults(
        func=cmd_hubspot_setup)
    s = sub.add_parser("serve", help="run the Dialo web app")
    s.add_argument("--port", type=int)
    s.set_defaults(func=cmd_serve)
    args = parser.parse_args(argv)
    try:
        return args.func(args)
    except (RuntimeError, ValueError) as error:
        print(f"dialo: {error}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
