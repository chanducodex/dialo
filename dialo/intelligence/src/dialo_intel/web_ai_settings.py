"""AI models (admins): which Claude back end Dialo runs on and its data terms, which Claude model analyses meetings
and which answers Dialo AI, their time limits, a test call through that same back end, and the meeting engine's
transcription state (read-only)."""
from __future__ import annotations

import threading
import time

from fastapi import APIRouter, Form, Request
from fastapi.responses import HTMLResponse

from dialo_intel import ai_backend, health_probe
from dialo_intel.accounts import Accounts
from dialo_intel.config import Settings
from dialo_intel.engine_client import EngineError
from dialo_intel.llm import LlmError, resolve_claude_executable
from dialo_intel.service import DialoService
from dialo_intel.settings_store import MODELS, PURPOSES, SettingsStore
from dialo_intel.web_common import Pages, go, require
from dialo_intel.web_meetings import MeetingAccess

HERE = "/settings/ai"
TEST_SCHEMA = {"type": "object", "properties": {"ok": {"type": "boolean"}}, "required": ["ok"],
               "additionalProperties": False}


def make_backend(model: str, timeout_s: int, env=None, client_factory=None):
    """The backend a test call uses: the one analysis and Dialo AI run on (`ai_backend`), for this model."""
    return ai_backend.backend_for_test(model, timeout_s, env=env, client_factory=client_factory)


def _claude_problem() -> str:
    """'' when the Claude Code program is found, else why not (its path isn't shown: it holds a user name)."""
    try:
        resolve_claude_executable()
    except LlmError as error:
        return str(error)
    return ""


def _failed(error: Exception, chosen: ai_backend.AiBackend, model: str) -> str:
    """Why a test call failed. The Claude API back end's reasons are Dialo's own words (a refused key, an unknown
    model, a timeout) and never hold the key; Claude Code's can echo paths, so only their kind is shown."""
    if chosen.kind == ai_backend.API and isinstance(error, LlmError):
        return f"The test failed on {chosen.label} with {model}: {error}"
    return f"The test failed ({error.__class__.__name__}) on {chosen.label} with {model}."


def ai_settings_router(service: DialoService, accounts: Accounts, settings: Settings, page: Pages,
                       access: MeetingAccess) -> APIRouter:
    router = APIRouter(prefix=HERE)
    store = SettingsStore(settings.data_dir / "dialo.db")
    testing = threading.Lock()

    def current(kind: str) -> list[dict]:
        fallback = ai_backend.default_model(kind, settings.claude_model)      # what runs while none is chosen
        return [{"purpose": key, "label": label, "model": store.model(key, fallback),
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
        backend = ai_backend.choose()
        problem = _claude_problem() if backend.kind == ai_backend.CLI else ""
        return page(request, "ai_settings.html", choices=current(backend.kind), models=MODELS, stt=stt(request),
                    claude_found=not problem, claude_problem=problem, backend=backend)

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
        chosen = ai_backend.choose()
        if chosen.problem:                  # Dialo's own words, naming settings: safe to show
            return go(HERE, error=f"The test can't run: {chosen.problem}")
        if not testing.acquire(blocking=False):
            return go(HERE, error="A test is already running.")
        model = store.model(purpose, ai_backend.default_model(chosen.kind, settings.claude_model))
        started = time.monotonic()
        try:
            used = make_backend(model, min(store.timeout(purpose, 120), 120))
            used.complete_json(system="Reply with JSON only.", prompt='Return {"ok": true}.', stdin_text="",
                               schema=TEST_SCHEMA)
        except Exception as error:
            return go(HERE, error=_failed(error, chosen, model))
        finally:
            testing.release()
        shown = getattr(used, "model", model)
        return go(HERE, message=f"{chosen.label} answered in {time.monotonic() - started:.1f} s with {shown}.")

    return router
