"""AI models (admins): which Claude model analyses meetings and which answers Dialo AI, their time limits, a
test call, and the meeting engine's transcription state (read-only)."""
from __future__ import annotations

import threading
import time

from fastapi import APIRouter, Form, Request
from fastapi.responses import HTMLResponse

from dialo_intel import health_probe
from dialo_intel.accounts import Accounts
from dialo_intel.config import Settings
from dialo_intel.engine_client import EngineError
from dialo_intel.llm import ClaudeCliBackend, LlmError, resolve_claude_executable
from dialo_intel.service import DialoService
from dialo_intel.settings_store import MODELS, PURPOSES, SettingsStore
from dialo_intel.web_common import Pages, go, require
from dialo_intel.web_meetings import MeetingAccess

HERE = "/settings/ai"
TEST_SCHEMA = {"type": "object", "properties": {"ok": {"type": "boolean"}}, "required": ["ok"],
               "additionalProperties": False}


def make_backend(model: str, timeout_s: int):
    """The backend a test call uses (replaced in tests)."""
    return ClaudeCliBackend(model=model, timeout_s=timeout_s)


def _claude_problem() -> str:
    """'' when the Claude Code program is found, else why not (its path isn't shown: it holds a user name)."""
    try:
        resolve_claude_executable()
    except LlmError as error:
        return str(error)
    return ""


def ai_settings_router(service: DialoService, accounts: Accounts, settings: Settings, page: Pages,
                       access: MeetingAccess) -> APIRouter:
    router = APIRouter(prefix=HERE)
    store = SettingsStore(settings.data_dir / "dialo.db")
    testing = threading.Lock()

    def current() -> list[dict]:
        return [{"purpose": key, "label": label, "model": store.model(key, settings.claude_model),
                 "timeout_s": store.timeout(key, default), "low": low, "high": high}
                for key, (label, default, (low, high)) in PURPOSES.items()]

    def stt(request: Request) -> dict:
        report = health_probe.probe(health_probe.meeting_api_url(settings) + "/health")
        try:
            override = access.own(request).transcription()
        except EngineError:
            override = {}
        return {"reachable": report.ok, "capabilities": health_probe.capabilities(report.body),
                "override": override, "error": report.error}

    @router.get("", response_class=HTMLResponse)
    def ai_page(request: Request):
        require(request, "users.manage")
        problem = _claude_problem()
        return page(request, "ai_settings.html", choices=current(), models=MODELS, stt=stt(request),
                    claude_found=not problem, claude_problem=problem)

    @router.post("")
    def save(request: Request, purpose: str = Form(""), model: str = Form(""), custom: str = Form(""),
             timeout_s: str = Form("")):
        user = require(request, "users.manage")
        chosen = custom if model == "custom" else model
        try:
            store.save_ai(purpose, chosen, timeout_s)
        except ValueError:
            return go(HERE, error="Pick a Claude model (sonnet, opus, haiku or a full claude-… id) and a time "
                                  "limit in range.")
        accounts.users.log(user.email, "changed the AI model", purpose, f"{store.model(purpose, '')}")
        return go(HERE, message=f"Saved. {PURPOSES[purpose][0]} uses {store.model(purpose, '')} from the next call.")

    @router.post("/test")
    def test(request: Request, purpose: str = Form("analysis")):
        require(request, "users.manage")
        if purpose not in PURPOSES:
            return go(HERE, error="Unknown purpose.")
        if not testing.acquire(blocking=False):
            return go(HERE, error="A test is already running.")
        model = store.model(purpose, settings.claude_model)
        started = time.monotonic()
        try:
            make_backend(model, min(store.timeout(purpose, 120), 120)).complete_json(
                system="Reply with JSON only.", prompt='Return {"ok": true}.', stdin_text="", schema=TEST_SCHEMA)
        except Exception as error:          # report the kind of failure, never its text (it can echo paths)
            return go(HERE, error=f"The test failed ({error.__class__.__name__}) with {model}.")
        finally:
            testing.release()
        return go(HERE, message=f"Claude ({model}) answered in {time.monotonic() - started:.1f} s.")

    return router
