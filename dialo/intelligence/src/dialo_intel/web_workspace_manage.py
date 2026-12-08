"""Workspace management: the list of the person's workspaces (personal, their other ones, and shared ones),
and new / attach a git repo / mount on or off / rename / archive / delete / share / leave, plus upload.

Everything goes to the engine with the person's own key, so the engine's owner and role checks apply; Dialo
checks every input first. A repository token is passed for the one clone and never kept, shown or logged.
Deleting is permanent, so the person types the workspace's id to confirm it.
"""
from __future__ import annotations

from typing import Callable

from fastapi import APIRouter, File, Form, Request, UploadFile
from fastapi.responses import HTMLResponse
from starlette.concurrency import run_in_threadpool

from dialo_intel import workspace_manage as wm
from dialo_intel.web_common import Pages, current_user, go
from dialo_intel.workspace_client import WorkspaceClient, WorkspaceError, clean_slug
from dialo_intel.workspace_view import workspace_url

HERE = "/workspace/manage"
MAX_TOKEN = 400

Clients = Callable[[object], WorkspaceClient]


def run(clients: Clients, request: Request, action, message: str, target: str = HERE):
    """Call the engine as the signed-in person, then go back to `target` with `message` or its refusal."""
    client = clients(current_user(request))
    try:
        action(client)
    except WorkspaceError as error:
        return go(target, error=str(error))
    finally:
        client.close()
    return go(target, message=message)


def manage_router(clients: Clients, page: Pages) -> APIRouter:
    router = APIRouter()             # included under /workspace by workspace_router

    @router.get("/manage", response_class=HTMLResponse)
    def manage(request: Request):
        client = clients(current_user(request))
        try:
            rows = wm.workspace_rows(client.attached(), client.active(), client.shared())
        except WorkspaceError as error:
            return page(request, "workspace_manage.html", rows=[], problem=str(error), labels=wm.ROLE_LABELS)
        finally:
            client.close()
        return page(request, "workspace_manage.html", rows=rows, problem="", labels=wm.ROLE_LABELS)

    @router.post("/new")
    def new(request: Request, name: str = Form(""), shared: str = Form("")):
        label = wm.clean_name(name) if name.strip() else None
        if name.strip() and label is None:
            return go(HERE, error="Name the workspace with up to 80 characters.")
        if not shared:
            return run(clients, request, lambda c: c.new(label), "New workspace created and switched on.")
        client = clients(current_user(request))
        try:
            workspace_id = client.share(str(client.new(label).get("slug") or ""))
        except WorkspaceError as error:
            return go(HERE, error=str(error))
        finally:
            client.close()
        return go(f"/workspace/about?ws={workspace_id}", message="Shared workspace created. Invite colleagues below.")

    @router.post("/attach")
    def attach(request: Request, repo: str = Form(""), ref: str = Form(""), token: str = Form("")):
        url, branch, secret = wm.clean_repo_url(repo), wm.clean_ref(ref), token.strip()
        if url is None:
            return go(HERE, error="Paste the repository's https link, for example https://github.com/team/notes.")
        if branch is None:
            return go(HERE, error="That branch or tag name isn't valid.")
        if len(secret) > MAX_TOKEN or any(ch.isspace() for ch in secret):
            return go(HERE, error="That access token isn't valid.")
        # the token is used by the engine for this one clone; it is never stored, logged or shown
        return run(clients, request, lambda c: c.attach(url, branch or None, secret or None),
                   "Repository attached and switched on.")

    @router.post("/mount")
    def mount(request: Request, slug: str = Form(""), ws: str = Form(""), on: str = Form("1")):
        switch_on = on == "1"
        if ws:
            workspace_id = clean_slug(ws)
            if workspace_id is None:
                return go(HERE, error="That workspace isn't one of yours.")
            return run(clients, request, lambda c: c.mount_shared(workspace_id, switch_on),
                       "Switched on." if switch_on else "Switched off. You're still a member.")
        target = clean_slug(slug)
        if target is None:
            return go(HERE, error="That workspace isn't one of yours.")
        return run(clients, request, lambda c: c.mount(target, switch_on),
                   "Switched on." if switch_on else "Switched off. Nothing was deleted.")

    @router.post("/rename")
    def rename(request: Request, slug: str = Form(""), name: str = Form("")):
        target, label = clean_slug(slug), wm.clean_name(name)
        if target is None or label is None:
            return go(HERE, error="Pick a workspace and give it a name of up to 80 characters.")
        return run(clients, request, lambda c: c.rename(target, label), "Renamed.")

    @router.post("/archive")
    def archive(request: Request, slug: str = Form(""), archived: str = Form("1")):
        target = clean_slug(slug)
        if target is None:
            return go(HERE, error="That workspace isn't one of yours.")
        keep = archived == "1"
        return run(clients, request, lambda c: c.archive(target, keep),
                   "Archived: switched off and kept." if keep else "Restored.")

    @router.post("/delete")
    def delete(request: Request, slug: str = Form(""), confirm: str = Form("")):
        target = clean_slug(slug)
        if target is None or confirm.strip() != target:
            return go(HERE, error="To delete a workspace, type its id exactly. Deleting can't be undone.")
        return run(clients, request, lambda c: c.delete(target), "Workspace deleted.")

    @router.post("/share")
    def share(request: Request, slug: str = Form("")):
        target = clean_slug(slug)
        if target is None:
            return go(HERE, error="Your personal workspace stays private. Share one of your other workspaces.")
        client = clients(current_user(request))
        try:
            workspace_id = client.share(target)
        except WorkspaceError as error:
            return go(HERE, error=str(error))
        finally:
            client.close()
        return go(f"/workspace/about?ws={workspace_id}", message="Sharing is on. Invite colleagues below.")

    @router.post("/unshare")
    def unshare(request: Request, ws: str = Form("")):
        workspace_id = clean_slug(ws)
        if workspace_id is None:
            return go(HERE, error="That workspace isn't one of yours.")
        return run(clients, request, lambda c: c.unshare(workspace_id), "Sharing is off. The workspace is private again.")

    @router.post("/leave")
    def leave(request: Request, ws: str = Form("")):
        workspace_id = clean_slug(ws)
        if workspace_id is None:
            return go(HERE, error="That workspace isn't one you're in.")
        return run(clients, request, lambda c: c.leave(workspace_id), "You left the workspace.")

    @router.post("/upload")
    async def upload(request: Request, file: UploadFile = File(...)):
        content = await file.read(wm.MAX_UPLOAD + 1)
        await file.close()
        try:
            name, kind = wm.check_upload(file.filename or "", content, file.content_type or "")
        except ValueError as error:
            return go("/workspace", error=str(error))
        client = clients(current_user(request))
        try:
            stored = await run_in_threadpool(client.upload, name, content, kind)
        except WorkspaceError as error:
            return go("/workspace", error=str(error))
        finally:
            client.close()
        path = str(stored.get("path") or "")
        return go(workspace_url([path], path) if path else "/workspace", message="Uploaded to your workspace.")

    return router
