"""A workspace's own page and the people in it: the README as its landing page, the purpose line the agent
reads, members (remove, change role), invites (with an email restriction, expiry and number of uses; list,
revoke), and joining with an invite code behind a consent screen.

An invite code is shown once, on the page that made it, with a copy button; it never travels in a URL
(codes are pasted into a form), so it can't end up in browser history or access logs. Member and invite
lists show only what the engine returns. The engine checks roles; Dialo also hides actions a role can't use.
"""
from __future__ import annotations

from datetime import datetime, timezone
from typing import Callable

from fastapi import APIRouter, Form, Request
from fastapi.responses import HTMLResponse

from dialo_intel import workspace_manage as wm
from dialo_intel.web_common import Pages, current_user, go
from dialo_intel.workspace_client import WorkspaceClient, WorkspaceError, clean_slug
from dialo_intel.workspace_view import render_file

DAY = 86_400
REASONS = {"expired": "This invite has expired.", "revoked": "This invite was revoked.",
           "exhausted": "This invite has been used up.", "used_up": "This invite has been used up."}

Clients = Callable[[object], WorkspaceClient]


def _when(epoch) -> str:
    try:
        return datetime.fromtimestamp(int(epoch), tz=timezone.utc).astimezone().strftime("%d %b %Y, %H:%M")
    except (TypeError, ValueError, OverflowError, OSError):
        return ""


def _about_url(key: str) -> str:
    return f"/workspace/about?ws={key}" if key else "/workspace/about"


def people_router(clients: Clients, page: Pages) -> APIRouter:
    router = APIRouter()             # included under /workspace by workspace_router

    def about_page(request: Request, key: str, *, new_invite: dict | None = None, status_code: int = 200):
        client = clients(current_user(request))
        try:
            role = next((m.get("role") for m in client.shared() if m.get("workspace_id") == key), None) if key else None
            purpose = client.purpose(key or None)
            files = client.tree(key or None)
            readme = client.file("README.md", key or None) if "README.md" in files else None
            members = invites = []
            if role in ("owner", "contributor"):
                members, invites = client.members(key), client.invites(key)
        except WorkspaceError as error:
            return page(request, "workspace_about.html", status_code=502 if error.status is None else 200,
                        problem=str(error), key=key, role=None, purpose="", readme=None, members=[], invites=[],
                        new_invite=None, labels=wm.ROLE_LABELS, roles=wm.ROLES, when=_when)
        finally:
            client.close()
        body = render_file("README.md", readme, files, ["README.md"], key or None)[1] if readme else None
        return page(request, "workspace_about.html", status_code=status_code, problem="", key=key, role=role,
                    purpose=purpose, readme=body, members=members,
                    invites=[i for i in invites if not i.get("revoked")], new_invite=new_invite,
                    labels=wm.ROLE_LABELS, roles=wm.ROLES, when=_when)

    def act(request: Request, key: str, action, message: str):
        client = clients(current_user(request))
        try:
            action(client)
        except WorkspaceError as error:
            return go(_about_url(key), error=str(error))
        finally:
            client.close()
        return go(_about_url(key), message=message)

    @router.get("/about", response_class=HTMLResponse)
    def about(request: Request, ws: str = "", slug: str = ""):
        key = clean_slug(ws or slug)
        if (ws or slug) and key is None:
            return go("/workspace/manage", error="That workspace isn't one of yours.")
        return about_page(request, key or "")

    @router.post("/purpose")
    def purpose(request: Request, ws: str = Form(""), purpose: str = Form("")):
        key = clean_slug(ws) if ws else ""
        if key is None:
            return go("/workspace/manage", error="That workspace isn't one of yours.")
        text = wm.clean_purpose(purpose)
        return act(request, key, lambda c: c.set_purpose(text, key or None),
                   "Purpose saved. The meeting agent reads it." if text else "Purpose cleared.")

    @router.post("/members/role")
    def member_role(request: Request, ws: str = Form(""), subject: str = Form(""), role: str = Form("")):
        key, who = clean_slug(ws), wm.clean_subject(subject)
        if key is None or who is None or role not in wm.ROLES:
            return go(_about_url(key or ""), error="Pick a member and a role.")
        return act(request, key, lambda c: c.set_role(key, who, role), f"Role changed to {wm.ROLE_LABELS[role]}.")

    @router.post("/members/remove")
    def member_remove(request: Request, ws: str = Form(""), subject: str = Form("")):
        key, who = clean_slug(ws), wm.clean_subject(subject)
        if key is None or who is None:
            return go(_about_url(key or ""), error="Pick a member to remove.")
        return act(request, key, lambda c: c.remove_member(key, who), "Member removed.")

    @router.post("/invites/new", response_class=HTMLResponse)
    def invite(request: Request, ws: str = Form(""), emails: str = Form(""), days: str = Form("7"),
               uses: str = Form("1")):
        key = clean_slug(ws)
        if key is None:
            return go("/workspace/manage", error="Share the workspace before inviting people.")
        try:
            allowed = wm.clean_emails(emails)
        except ValueError as error:
            return go(_about_url(key), error=str(error))
        lifetime, count = wm.clean_number(days, 1, 30, 7) * DAY, wm.clean_number(uses, 1, 50, 1)
        client = clients(current_user(request))
        try:
            minted = client.mint_invite(key, lifetime, count, allowed)
        except WorkspaceError as error:
            return go(_about_url(key), error=str(error))
        finally:
            client.close()
        code = str(minted.get("token") or "")
        join = str(request.base_url).rstrip("/") + "/workspace/join"
        shown = {"code": code, "join": join, "expires": _when(minted.get("expires_at")), "uses": count,
                 "emails": allowed}
        # rendered once, on this response only: the code is never put in a URL or a banner
        return about_page(request, key, new_invite=shown)

    @router.post("/invites/revoke")
    def revoke(request: Request, ws: str = Form(""), invite_id: str = Form("")):
        key, invite_key = clean_slug(ws), wm.clean_id(invite_id)
        if key is None or invite_key is None:
            return go(_about_url(key or ""), error="Pick an invite to revoke.")
        return act(request, key, lambda c: c.revoke_invite(key, invite_key), "Invite revoked.")

    @router.get("/join", response_class=HTMLResponse)
    def join_form(request: Request):
        return page(request, "workspace_join.html", preview=None, code="", problem="")

    @router.post("/join", response_class=HTMLResponse)
    def join_preview(request: Request, code: str = Form("")):
        token = wm.clean_code(code)
        preview = None
        if token is not None:
            client = clients(current_user(request))
            try:
                preview = client.preview_invite(token)
            except WorkspaceError as error:
                return page(request, "workspace_join.html", preview=None, code="", problem=str(error))
            finally:
                client.close()
        if preview is None:
            return page(request, "workspace_join.html", preview=None, code="",
                        problem="That invite code doesn't work. Check you copied all of it.")
        reason = "" if preview.get("valid") else REASONS.get(str(preview.get("reason") or ""), "This invite can't be used.")
        return page(request, "workspace_join.html", preview=preview, code=token if not reason else "", problem=reason,
                    expires=_when(preview.get("expires_at")), labels=wm.ROLE_LABELS)

    @router.post("/join/accept")
    def join_accept(request: Request, code: str = Form("")):
        token = wm.clean_code(code)
        if token is None:
            return go("/workspace/join", error="That invite code doesn't work.")
        client = clients(current_user(request))
        try:
            joined = client.accept_invite(token)
        except WorkspaceError as error:
            return go("/workspace/join", error=str(error))
        finally:
            client.close()
        workspace_id = clean_slug(str(joined.get("workspace_id") or ""))
        target = f"/workspace?slug={workspace_id}" if workspace_id else "/workspace"
        return go(target, message="You joined the workspace. It's switched on for you.")

    return router
