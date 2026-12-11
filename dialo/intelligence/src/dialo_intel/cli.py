"""`dialo` command: serve the web app, analyse one meeting, or print the weekly digest."""
from __future__ import annotations

import argparse
import json
import logging
import sys
from dataclasses import replace
from pathlib import Path
from typing import Callable

from dialo_intel import log_redact
from dialo_intel.accounts import AccountError, Accounts
from dialo_intel.cli_mail import add_parser as add_mail_parser
from dialo_intel.cli_retention import add_parser as add_retention_parser
from dialo_intel.cli_trackers import add_parser as add_trackers_parser
from dialo_intel.config import Settings
from dialo_intel.digest import build_digest
from dialo_intel.engine_admin import EngineAdmin
from dialo_intel.engine_client import CaptionsFolder, CaptionsSource, EngineClient, EngineError
from dialo_intel.fields_store import FieldStore
from dialo_intel.context_store import ContextStore
from dialo_intel.followup_store import FollowUpStore
from dialo_intel.llm_api import build_backends
from dialo_intel.settings_store import SettingsStore
from dialo_intel.service import DialoService
from dialo_intel.store import Store
from dialo_intel.users import UserStore

log = logging.getLogger("dialo")
ASK_TIMEOUT_S = 120
ANALYSIS_TIMEOUT_S = 600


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


class NoCaptions:
    """Captions need `docker cp` on the engine's host; a server deployment turns them off."""

    def lines(self, meeting_id: int) -> list:
        return []


def build_service(settings: Settings) -> DialoService:
    # The Claude API when a key is set (DIALO_LLM=api|cli to force), else the Claude CLI; the AI models page
    # picks the model either way, read on every call
    llm, ask_llm, label = build_backends(SettingsStore(settings.data_dir / "dialo.db"), cli_model=settings.claude_model,
                                         analysis_timeout_s=ANALYSIS_TIMEOUT_S, ask_timeout_s=ASK_TIMEOUT_S)
    captions = (CaptionsFolder(Path(settings.captions_dir)) if settings.captions_dir
                else CaptionsSource(settings.docker_bin, settings.bot_container_prefix) if settings.captions
                else NoCaptions())
    service = DialoService(captions=captions, llm=llm, ask_llm=ask_llm,
                           store=Store(settings.data_dir / "dialo.db"),
                           model_name=label, hubspot_token=settings.hubspot_token,
                           lookback_h=settings.auto_analyze_lookback_h,
                           fields=FieldStore(settings.data_dir / "dialo.db"),   # the admins' custom AI fields
                           follow_up_styles=FollowUpStore(settings.data_dir / "dialo.db"))
    service.company_context = ContextStore(settings.data_dir / "dialo.db")      # the admins' company context
    return service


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


def cmd_password_link(args: argparse.Namespace) -> int:
    """Recovery: a one-time set-password link for an account (whoever can run this can read Dialo's data)."""
    settings = _settings(args)
    try:
        token = build_accounts(settings).recovery_link(args.email)
    except AccountError as error:
        print(error, file=sys.stderr)
        return 1
    print(f"{settings.public_url}/set-password?token={token}")
    print("It works once, for 24 hours. Earlier links for this account stop working.")
    return 0


def cmd_require_password_change(args: argparse.Namespace) -> int:
    """For a password somebody else knows (a temporary one): the person must choose their own before anything else."""
    try:
        user = build_accounts(_settings(args)).require_password_change(args.email)
    except AccountError as error:
        print(error, file=sys.stderr)
        return 1
    print(f"{user.email} must choose a new password at their next page.")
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


def cmd_planner_handback(args: argparse.Namespace) -> int:
    """Give recording back to the engine's own auto-join, after DIALO_PLAN_RECORDINGS was switched off."""
    from dialo_intel.plan_store import PlanStore
    from dialo_intel.scheduler import RecordingPlanner

    settings = replace(_settings(args), plan_recordings=False)
    planner = RecordingPlanner(build_accounts(settings), PlanStore(settings.data_dir / "dialo.db"), settings)
    count = planner.hand_back(force=True)
    done = planner.plans.state("handed_back") == "done"
    print(f"Handed {count} person(s) back to the engine's own auto-join"
          f"{'' if done else '; some could not be reached, run it again'}.")
    return 0 if done else 1


def serve_options(settings: Settings) -> dict:
    """uvicorn's settings. X-Forwarded-* counts only behind the proxy and only from its own address
    (DIALO_FORWARDED_ALLOW_IPS), so no other client can spoof its address; open live streams get 5 seconds
    to close on shutdown instead of holding a deploy up."""
    return {"host": settings.host, "port": settings.port, "log_level": "info", "proxy_headers": settings.behind_proxy,
            "forwarded_allow_ips": settings.forwarded_allow_ips if settings.behind_proxy else None,
            "timeout_graceful_shutdown": 5}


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
    uvicorn.run(app, **serve_options(settings))
    return 0


def main(argv: list[str] | None = None) -> int:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
    log_redact.install()                     # link tokens never reach the app log, whichever logger writes them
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
    sub.add_parser("planner-handback", help="after turning the recording planner off: let the engine's own "
                   "auto-join record again").set_defaults(func=cmd_planner_handback)
    link = sub.add_parser("password-link", help="print a one-time set-password link for an account (recovery)")
    link.add_argument("email")
    link.set_defaults(func=cmd_password_link)
    add_mail_parser(sub)
    add_retention_parser(sub)                # dialo retention [--dry-run]
    add_trackers_parser(sub)                 # trackers-backfill: past meetings' transcripts
    flag = sub.add_parser("require-password-change", help="make an account choose its own password at its next page "
                          "(for one whose password is a temporary one)")
    flag.add_argument("--email", required=True)
    flag.set_defaults(func=cmd_require_password_change)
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
