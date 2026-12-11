"""Chat: conversations with Dialo that remember what was said, over the meetings you may see.

A chat can be pinned to one meeting (?meeting=), one customer account (?account=) or one workspace file
(?file=), or re-pinned later from its Context panel (pin=meeting:6, account:acme.com, file:path or all); otherwise
it answers from the reports and transcript moments that best match each question, among every meeting you may read
(ask_retrieval). Text files can be attached. Every chat belongs to one person:
nobody else can open, rename, re-pin, delete or attach to it. The page's script sends questions with fetch and asks
for JSON ({"location": ...}) so it can show a "thinking" row; without script the same forms post and redirect.
"""
from __future__ import annotations

import logging
import re
from datetime import datetime
from urllib.parse import quote

from fastapi import APIRouter, File, Form, Request, UploadFile
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse

from dialo_intel.accounts import Accounts
from dialo_intel.accounts_view import outside_domains, own_domains
from dialo_intel.ask_retrieval import Retriever
from dialo_intel.chat_ai import (MAX_ATTACHMENT_BYTES, SUGGESTIONS, Material, Turn, answer_turn, clean_attachment,
                                 file_material, found_material, meeting_material, with_attachments)
from dialo_intel.chat_store import MAX_ATTACHMENTS, ChatStore
from dialo_intel.chat_view import chat_groups, cited_meetings, matching, shown_messages
from dialo_intel.config import Settings
from dialo_intel.engine_client import EngineError, meeting_ref
from dialo_intel.log_redact import describe_error
from dialo_intel.notes_overlay import edited
from dialo_intel.service import DialoService, is_settled
from dialo_intel.skills_store import SkillStore, expand
from dialo_intel.web_common import Pages, current_user, go
from dialo_intel.web_meeting_tools import ASK_BUSY, ASK_FAILED, ASK_GATE, visible_analyses
from dialo_intel.web_meetings import NOT_FOUND, MeetingAccess
from dialo_intel.workspace_client import WorkspaceError, clean_path, client_for_key

log = logging.getLogger("dialo.chat")
DOMAIN = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?(?:\.[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?)+")
MAX_QUESTION = 2000
MAX_PIN_MEETINGS = 30                  # the Context panel's "Change" list: the newest meetings you may see
NO_CHAT = "That chat doesn't exist, or it isn't yours."
NO_PIN = "Dialo can't answer from that. Pick a meeting or an account from the list."


class ContextError(ValueError):
    """The pinned meeting, account or file can't be used; the message is safe to show."""


def clean_context(meeting: str = "", account: str = "", file: str = "") -> dict:
    """At most one pinned context, checked for shape (access is checked when it's used)."""
    if meeting.strip().isascii() and meeting.strip().isdigit():
        return {"meeting": int(meeting.strip())}
    domain = account.strip().lower()
    if domain and DOMAIN.fullmatch(domain):
        return {"account": domain}
    path = clean_path(file) if file else None
    return {"file": path} if path else {}


def context_kind(context: dict) -> str:
    return next((k for k in ("meeting", "account", "file") if k in context), "")


def context_label(context: dict) -> str:
    kind = context_kind(context)
    return {"meeting": f"Meeting #{context.get('meeting')}", "account": f"Account {context.get('account')}",
            "file": f"File {context.get('file')}"}.get(kind, "All the meetings you can see")


def context_from_pin(pin: str) -> dict | None:
    """'' or 'all' -> {} (every meeting you may see); 'meeting:6', 'account:acme.com' or 'file:notes/a.md' -> that
    pin, checked for shape; anything else -> None."""
    kind, _, value = (pin or "").strip().partition(":")
    if kind in ("", "all") and not value:
        return {}
    if kind in ("meeting", "account", "file") and value:
        context = clean_context(**{kind: value})
        return context if context_kind(context) == kind else None
    return None


def pin_of(context: dict) -> str:
    kind = context_kind(context)
    return f"{kind}:{context[kind]}" if kind else "all"


def reply(request: Request, redirect: RedirectResponse):
    """Where to go next: JSON for the page's script (it shows a "thinking" row, then goes there), else a redirect."""
    if "application/json" in request.headers.get("accept", ""):
        return JSONResponse({"location": redirect.headers["location"]})
    return redirect


def skill_values(context: dict, material: Material) -> dict:
    """What a skill's {meeting} and {account} mean in this chat."""
    kind = context_kind(context)
    return {"meeting": material.label.split(": ", 1)[-1] if kind == "meeting" else "",
            "account": context.get("account", "") if kind == "account" else ""}


def clean_question(raw: str) -> str | None:
    text = (raw or "").strip()
    return text[:MAX_QUESTION] if text else None


def chat_router(service: DialoService, accounts: Accounts, settings: Settings, page: Pages,
                access: MeetingAccess, store: ChatStore | None = None, skills: SkillStore | None = None) -> APIRouter:
    router = APIRouter(prefix="/chat")
    chats = store or ChatStore(settings.data_dir / "dialo.db")
    saved = skills or SkillStore(settings.data_dir / "dialo.db")
    retriever = Retriever(service, accounts, settings, access)

    def material_for(request: Request, context: dict, question: str = "", earlier: str = "") -> Material:
        """What this chat answers from. Across meetings (all, or one account's) that is the reports and transcript
        moments that best match the question, with the person's previous question as extra words to search for."""
        kind, user = context_kind(context), current_user(request)
        if kind == "meeting":
            try:
                engine, row = access(request, int(context["meeting"]))
                _source, lines = service.transcript(engine, int(context["meeting"]), settled=is_settled(row))
            except EngineError as error:
                raise ContextError(NOT_FOUND if error.refused else str(error)) from error
            return meeting_material(meeting_ref(row), lines,          # the notes with people's edits (notes_overlay)
                                    edited(service, service.store.get(int(context["meeting"]))))
        if kind == "file":
            try:
                text = client_for_key(settings.engine_url, user.engine_key).file(context["file"])
            except WorkspaceError as error:
                raise ContextError(str(error)) from error
            if text is None:
                raise ContextError("That file isn't in your workspace.")
            return file_material(context["file"], text)
        seen = visible_analyses(service, access, request)
        if kind == "account":
            own = own_domains(settings.allowed_email_domains, [u.email for u in accounts.users.all()])
            rows = service.store.meeting_rows([s.meeting.meeting_id for s in seen if s.meeting.meeting_id is not None])
            seen = [s for s in seen if context["account"] in outside_domains(rows.get(s.meeting.meeting_id), own)]
            if not seen:
                raise ContextError("There's no account by that name among the meetings you can see.")
            found = retriever.for_question(request, question, seen=seen, moments_within_seen=True, context=earlier)
            return found_material(list(found.reports), list(found.moments), f"Account {context['account']}")
        found = retriever.for_question(request, question, seen=seen, context=earlier)
        return found_material(list(found.reports), list(found.moments), "All the meetings you can see")

    def pin_choices(request: Request) -> dict:
        """What the Context panel offers to pin: the accounts and the newest meetings this person may see."""
        seen = [s for s in visible_analyses(service, access, request) if s.meeting.meeting_id is not None]
        own = own_domains(settings.allowed_email_domains, [u.email for u in accounts.users.all()])
        rows = service.store.meeting_rows([s.meeting.meeting_id for s in seen])
        domains = sorted({d for s in seen for d in outside_domains(rows.get(s.meeting.meeting_id), own)})
        meetings = [{"id": s.meeting.meeting_id, "title": s.meeting.title or s.meeting.native_id,
                     "when": s.meeting.started_at.strftime("%d %b") if s.meeting.started_at else ""}
                    for s in seen[:MAX_PIN_MEETINGS]]
        return {"accounts": domains, "meetings": meetings, "seen": len(seen)}

    def pinned_view(context: dict, choices: dict) -> dict:
        """The pinned context as the panel shows it: a name, a detail line and a link to open it."""
        kind = context_kind(context)
        if kind == "meeting":
            title = next((m["title"] for m in choices["meetings"] if m["id"] == context["meeting"]), "")
            return {"kind": kind, "label": title or context_label(context), "detail": "Its transcript and report",
                    "href": f"/meetings/{context['meeting']}", "open": "Open the meeting"}
        if kind == "account":
            return {"kind": kind, "label": context["account"], "detail": "Every meeting with this account",
                    "href": f"/accounts/{context['account']}", "open": "Open the account"}
        if kind == "file":
            path = quote(context["file"])
            return {"kind": kind, "label": context["file"].rsplit("/", 1)[-1], "detail": context["file"],
                    "href": f"/workspace?open={path}&f={path}", "open": "Open the file"}
        seen = choices.get("seen", 0)
        return {"kind": "", "label": "All the meetings you can see",
                "detail": f"For each question, the reports and transcript moments that best match it, from the "
                          f"{seen} analysed meeting{'' if seen == 1 else 's'} you can see",
                "href": "", "open": ""}

    def show(request: Request, chat, context: dict, status_code: int = 200):
        user = current_user(request)
        find = " ".join(request.query_params.get("find", "").split())[:80]
        listed = chats.chats(user.id)
        messages = chats.messages(user.id, chat.id) if chat else []
        linked = sorted({i for m in messages for i in m.links.values() if isinstance(i, int)})
        titles = {s.meeting.meeting_id: s.meeting.title or s.meeting.native_id
                  for s in service.store.get_many(linked).values()} if linked else {}
        shown = shown_messages(messages, titles)
        choices = pin_choices(request)
        return page(request, "chat.html", status_code=status_code, chats=listed, chat=chat, find=find,
                    chat_groups=chat_groups(matching(listed, find), datetime.now().astimezone()),
                    messages=shown, cited=cited_meetings(shown),
                    attachments=chats.attachments(user.id, chat.id) if chat else [], context=context,
                    context_label=context_label(context), pinned=pinned_view(context, choices), pin=pin_of(context),
                    pin_choices=choices, suggestions=SUGGESTIONS[context_kind(context)],
                    max_kb=MAX_ATTACHMENT_BYTES // 1000, max_files=MAX_ATTACHMENTS)

    @router.get("", response_class=HTMLResponse)
    def new_chat(request: Request, meeting: str = "", account: str = "", file: str = "", pin: str = ""):
        context = (context_from_pin(pin) or {}) if pin else clean_context(meeting, account, file)
        return show(request, None, context)

    @router.get("/{chat_id}", response_class=HTMLResponse)
    def open_chat(request: Request, chat_id: int):
        chat = chats.chat(current_user(request).id, chat_id)
        if chat is None:
            return page(request, "error.html", status_code=404, problem=NO_CHAT)
        return show(request, chat, chat.context)

    @router.post("/send")
    def send(request: Request, question: str = Form(""), chat_id: str = Form(""), meeting: str = Form(""),
             account: str = Form(""), file: str = Form("")):
        user, asked = current_user(request), clean_question(question)
        chat = chats.chat(user.id, int(chat_id)) if chat_id.isascii() and chat_id.isdigit() else None
        if chat_id and chat is None:
            return reply(request, go("/chat", error=NO_CHAT))
        context = chat.context if chat else clean_context(meeting, account, file)
        if asked is None:
            return reply(request, go(f"/chat/{chat.id}" if chat else "/chat", error="Type a question first."))
        said = chats.messages(user.id, chat.id) if chat else []
        earlier = next((m.content for m in reversed(said) if m.role == "user"), "")      # "and their budget?"
        try:
            material = material_for(request, context, asked, earlier)
        except ContextError as error:
            return reply(request, go(f"/chat/{chat.id}" if chat else "/chat", error=str(error)))
        asked, skill = expand(saved, user.id, asked, skill_values(context, material))     # '/deal-risk ...'
        chat = chat or chats.create(user.id, skill.name if skill else asked, context)
        attached = [(a.name, a.content) for a in chats.attachments(user.id, chat.id)]
        history = [Turn(m.role, m.content) for m in chats.messages(user.id, chat.id)]
        try:
            with ASK_GATE.turn(user.id):
                answer, links = answer_turn(service.ask_llm, asked, history, with_attachments(material, attached))
        except (RuntimeError, ValueError) as error:
            log.warning("chat %s turn failed: %s", chat.id, describe_error(error))
            return reply(request, go(f"/chat/{chat.id}", error=ASK_BUSY if str(error) == ASK_BUSY else ASK_FAILED))
        chats.add_message(user.id, chat.id, "user", asked)
        chats.add_message(user.id, chat.id, "assistant", answer.answer,
                          [c.model_dump() for c in answer.citations], links)
        return reply(request, go(f"/chat/{chat.id}", anchor="#latest"))

    @router.post("/attach")
    def attach(request: Request, upload: UploadFile = File(...), chat_id: str = Form(""), meeting: str = Form(""),
               account: str = Form(""), file: str = Form("")):
        user = current_user(request)
        chat = chats.chat(user.id, int(chat_id)) if chat_id.isascii() and chat_id.isdigit() else None
        if chat_id and chat is None:
            return go("/chat", error=NO_CHAT)
        cleaned = clean_attachment(upload.filename or "", upload.file.read(MAX_ATTACHMENT_BYTES + 1))
        here = f"/chat/{chat.id}" if chat else "/chat"
        if cleaned is None:
            return go(here, error=f"Attach a UTF-8 .txt, .md or .csv file up to {MAX_ATTACHMENT_BYTES // 1000} KB.")
        chat = chat or chats.create(user.id, f"About {cleaned[0]}", clean_context(meeting, account, file))
        if chats.attach(user.id, chat.id, *cleaned) is None:
            return go(f"/chat/{chat.id}", error="A chat holds at most five attached files.")
        return go(f"/chat/{chat.id}", message=f"Attached {cleaned[0]}. Dialo reads it with every question in this chat.")

    @router.post("/{chat_id}/detach/{attachment_id}")
    def detach(request: Request, chat_id: int, attachment_id: int):
        if not chats.detach(current_user(request).id, chat_id, attachment_id):
            return go("/chat", error=NO_CHAT)
        return go(f"/chat/{chat_id}", message="Removed the file from this chat.")

    @router.post("/{chat_id}/rename")
    def rename(request: Request, chat_id: int, title: str = Form("")):
        if not chats.rename(current_user(request).id, chat_id, title):
            return go("/chat", error=NO_CHAT)
        return go(f"/chat/{chat_id}", message="Renamed.")

    @router.post("/{chat_id}/context")
    def change_context(request: Request, chat_id: int, pin: str = Form("")):
        user = current_user(request)
        if chats.chat(user.id, chat_id) is None:
            return go("/chat", error=NO_CHAT)
        context = context_from_pin(pin)
        if context is None:
            return go(f"/chat/{chat_id}", error=NO_PIN)
        chats.set_context(user.id, chat_id, context)
        label = context_label(context)
        return go(f"/chat/{chat_id}", message=f"This chat now answers from {label[:1].lower()}{label[1:]}.")

    @router.post("/{chat_id}/delete")
    def delete(request: Request, chat_id: int):
        if not chats.delete(current_user(request).id, chat_id):
            return go("/chat", error=NO_CHAT)
        return go("/chat", message="Chat deleted.")

    return router
