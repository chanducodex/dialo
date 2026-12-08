"""Workspace: the person's git-backed notes from the meeting engine, in Dialo.

Files open as tabs (the open set travels in the URL, so no script is needed), markdown renders safely
with [[wikilinks]], the git panel shows branch, changes, commits and diffs, and GitHub sync pushes,
pulls or publishes with a token the engine keeps (Dialo never sees it again). "Ask about this file"
uses the same Dialo AI rules as meetings: the question on stdin, quotes checked word for word.
"""
from __future__ import annotations

import logging
from datetime import date

from fastapi import APIRouter, Form, Query, Request
from fastapi.responses import HTMLResponse, RedirectResponse, Response

from dialo_intel.accounts import Accounts
from dialo_intel.ask import SYSTEM, Answer, answer_schema, clean_question, verified
from dialo_intel.config import Settings
from dialo_intel.service import DialoService
from dialo_intel.web_common import Pages, current_user, go
from dialo_intel.web_meeting_tools import ASK_BUSY, ASK_FAILED, AskGate
from dialo_intel.web_meetings import MeetingAccess
from dialo_intel.workspace_client import (WorkspaceClient, WorkspaceError, clean_path, clean_repo_name, clean_sha,
                                          clean_slug, client_for_key)
from dialo_intel.web_workspace_manage import manage_router
from dialo_intel.web_workspace_people import people_router
from dialo_intel.workspace_manage import SYSTEM_SLUG, file_changes
from dialo_intel.workspace_search import Found, search_files
from dialo_intel.workspace_create import MAX_BYTES, MAX_NAME, new_file, new_folder, renamed
from dialo_intel.workspace_files import download_name, folder_zip, media_type
from dialo_intel.workspace_tree import (build_nodes, crumbs, file_label, folder_choices, folder_label,
                                        open_folders)
from dialo_intel.workspace_view import build_tree, diff_lines, render_file, tabs, workspace_url

log = logging.getLogger("dialo.workspace")
DOC_PROMPT = ("Answer the QUESTION at the top of standard input using only the DOCUMENT below it. "
              "In 'where', give the heading the quote is under, or 'top' when there is none.")
MAX_DOC_CHARS = 200_000
MAX_TOKEN = 400


def client_for(settings: Settings, user) -> WorkspaceClient:
    """The signed-in person's own workspace, through their own engine key."""
    return client_for_key(settings.engine_url, user.engine_key)


def ask_document(llm, question: str, path: str, text: str) -> Answer:
    material = f"FILE: {path}\n{text[:MAX_DOC_CHARS]}"
    raw = llm.complete_json(system=SYSTEM, prompt=DOC_PROMPT, schema=answer_schema(),
                            stdin_text=f"QUESTION:\n{question}\n\nDOCUMENT:\n{material}")
    return verified(Answer.model_validate(raw), material)


def parse_slug(raw: str | None) -> str | None:
    """A workspace slug, or the person's private system workspace (_system)."""
    return SYSTEM_SLUG if (raw or "").strip() == SYSTEM_SLUG else clean_slug(raw)


def _search(client: WorkspaceClient, query: str, mounts: list[dict], system: bool,
            within: tuple[str | None, str] | None = None) -> Found:
    """Find a file by name, or by the words in it, across every mounted workspace (and the system one when shown).
    `within` = (workspace slug, folder) keeps the search inside one folder ("Find in folder")."""
    slugs = [None if m.get("primary") else m.get("slug") for m in mounts]
    slugs = [s for s in slugs if s is None or parse_slug(s)] + ([SYSTEM_SLUG] if system else [])
    labels = {(None if m.get("primary") else m.get("slug")) or "": m.get("name") or ("Personal" if m.get("primary")
                                                                                      else m.get("slug")) for m in mounts}
    trees = {}
    for slug in ([within[0]] if within else dict.fromkeys(slugs)):
        try:
            trees[slug or ""] = client.tree(slug)
        except WorkspaceError:
            continue                    # one unreadable workspace doesn't stop the search
    if within:
        trees = {key: [f for f in files if f.startswith(within[1] + "/")] for key, files in trees.items()}
    def read(path: str, slug: str | None) -> str | None:
        try:
            return client.file(path, slug)
        except WorkspaceError:
            return None                 # one unreadable note doesn't stop the search

    return search_files(query, trees, read, {**labels, SYSTEM_SLUG: "System"})


def _first_with_notes(mounts: list[dict]) -> str | None:
    """Another mounted workspace to land on when the personal one is still empty."""
    return next((m.get("slug") for m in mounts if not m.get("primary") and clean_slug(m.get("slug"))), None)


def _default_file(files: list[str]) -> str | None:
    return "README.md" if "README.md" in files else (files[0] if files else None)


def _sync_note(action: str, result: dict) -> str:
    if action == "push":
        return f"Pushed {result.get('branch') or 'the branch'} to GitHub ({str(result.get('head_sha') or '')[:7]})."
    if action == "pull":
        behind = int(result.get("behind_before") or 0)
        return f"Pulled {behind} new commit{'s' if behind != 1 else ''} from GitHub." if result.get("updated") else \
            "Pulled: already up to date."
    return f"Published to {result.get('repo_url') or 'GitHub'}."


def workspace_router(service: DialoService, accounts: Accounts, settings: Settings, page: Pages,
                     access: MeetingAccess) -> APIRouter:
    router = APIRouter(prefix="/workspace")
    gate = AskGate(at_once=1)            # its own gate: one workspace question at a time overall

    def view(request: Request, *, slug: str | None, raw_open: str, active: str, commit: str, cpath: str,
             answer: Answer | None = None, asked: str = "", status_code: int = 200, query: str = "",
             system: bool = False, land: bool = False, draft: dict | None = None, within: str | None = None):
        user = current_user(request)
        client = client_for(settings, user)
        try:
            files = client.tree(slug)
            git, remote = client.git(slug), client.remote(slug)
            token, mounts = client.token_status(), client.active()
            if land and slug is None and not files and not git.get("branch") and (other := _first_with_notes(mounts)):
                return RedirectResponse(workspace_url([], None, other), status_code=303)
            found = _search(client, query, mounts, system, (slug, within) if within else None) if query else Found()
            sha = clean_sha(commit)
            shown_path = None if sha else (clean_path(active) or (None if raw_open else _default_file(files)))
            open_tabs = tabs(raw_open, shown_path, files, slug)
            current = next((t.path for t in open_tabs if t.active), None)
            meta, body, missing = [], None, False
            if current:
                content = client.file(current, slug)
                missing = content is None
                if content is not None:
                    meta, body = render_file(current, content, files, [t.path for t in open_tabs], slug)
            diff = client.show(sha, clean_path(cpath), slug) if sha else None
        except WorkspaceError as error:
            return page(request, "workspace.html", status_code=502 if error.status is None else 200,
                        problem=str(error), files=[], tree=[], tabs=[], git=None, remote=None, token=None,
                        mounts=[], slug=slug, empty=False, query=query, found=[], search=Found(), system=system,
                        nodes=(), open_folders=set(), draft=None, folders=[])
        finally:
            client.close()
        scope = f"workspace:{slug or ''}:{current}" if current else ""
        return page(request, "workspace.html", status_code=status_code, problem="", files=files,
                    tree=build_tree(files), nodes=build_nodes(files), open_folders=open_folders(current, files),
                    draft=draft, folders=folder_choices(files),
                    tabs=open_tabs, label=file_label, crumbs=crumbs(current) if current else [], current=current, meta=meta, body=body, missing=missing,
                    git=git, remote=remote, token=token, mounts=mounts, slug=slug,
                    empty=not files and not git.get("branch"), commit=sha, diff=diff,
                    diff_rows=diff_lines(diff.get("diff", "")) if diff else [], answer=answer, asked=asked,
                    history=service.store.questions(user.id, scope, limit=3) if scope else [],
                    open_list=",".join(t.path for t in open_tabs), here=workspace_url([t.path for t in open_tabs], current, slug),
                    workspace_url=workspace_url, query=query, found=found.hits, search=found, system=system,
                    within=within, within_label=" › ".join(crumbs(within + "/x")[:-1]) if within else "",
                    changes=file_changes(current, git) if current else None, system_slug=SYSTEM_SLUG)

    @router.get("", response_class=HTMLResponse)
    def workspace(request: Request, open: str = "", f: str = "", slug: str = "", commit: str = "", path: str = "",
                  q: str = "", system: str = "", personal: str = "", new: str = "", into: str = Query("", alias="in"),
                  within: str = ""):
        # a bare /workspace lands on a workspace with notes when the personal one is still empty; ?personal=1 stays
        land = personal != "1" and not (slug or open or f or commit or q or new)
        draft = ({"kind": new, "folder": clean_path(into) or "", "name": "", "content": "", "error": ""}
                 if new in ("file", "folder") else None)            # the New file form, opened by a plain link
        return view(request, slug=parse_slug(slug), raw_open=open[:2000], active=f, commit=commit, cpath=path,
                    query=" ".join(q.split())[:100], system=system == "1" or parse_slug(slug) == SYSTEM_SLUG,
                    land=land, draft=draft, within=clean_path(within))

    @router.post("/files/new", response_class=HTMLResponse)
    def create(request: Request, kind: str = Form("file"), folder: str = Form(""), name: str = Form(""),
               content: str = Form(""), slug: str = Form(""), open: str = Form("")):
        """A new file or folder, from the toolbar or a folder's right-click menu. A refusal shows the form again
        with what was typed, so nothing is lost."""
        workspace_slug, making = parse_slug(slug), "folder" if kind == "folder" else "file"
        draft = {"kind": making, "folder": folder.strip()[:300], "name": name[:MAX_NAME + 20],
                 "content": content[:MAX_BYTES], "error": ""}
        made = (new_folder(folder, name, date.today()) if making == "folder"
                else new_file(folder, name, content, date.today()))

        def again(error: str, status: int):
            return view(request, slug=workspace_slug, raw_open=open[:2000], active="", commit="", cpath="",
                        draft={**draft, "error": error}, status_code=status)

        if isinstance(made, str):
            return again(made, 400)
        client = client_for(settings, current_user(request))
        try:
            client.create_file(made.path, made.content, workspace_slug)
        except WorkspaceError as error:
            return again(str(error), error.status if error.status in (403, 409, 413) else 502)
        finally:
            client.close()
        opened = [p for p in open[:2000].split(",") if p]
        message = (f"Created the folder {folder_label(made.path.split('/')[-2])}." if making == "folder"
                   else f"Created {file_label(made.path)}.")
        return go(workspace_url([*opened, made.path], made.path, workspace_slug), message=message)

    def _after(open_raw: str, gone: str, add: str | None, slug: str | None) -> str:
        """The tabs after a file or folder moved or went: anything at or under `gone` closes, `add` opens."""
        kept = [p for p in open_raw[:2000].split(",") if p and p != gone and not p.startswith(gone + "/")]
        return workspace_url([*kept, add] if add else kept, add, slug)

    @router.post("/files/move")
    def move(request: Request, source: str = Form(""), kind: str = Form("file"), folder: str = Form(""),
             name: str = Form(""), slug: str = Form(""), open: str = Form("")):
        workspace_slug, path = parse_slug(slug), clean_path(source)
        back = _after(open, "", None, workspace_slug) if path is None else workspace_url([], path, workspace_slug)
        if path is None:
            return go(back, error="Pick a file or folder to rename.")
        target = renamed(path, "folder" if kind == "folder" else "file", folder, name)
        if "/" not in target and not clean_path(target):
            return go(workspace_url([p for p in open.split(",") if p], None, workspace_slug), error=target)
        client = client_for(settings, current_user(request))
        try:
            client.move(path, target, workspace_slug)
        except WorkspaceError as error:
            return go(workspace_url([p for p in open.split(",") if p], None, workspace_slug), error=str(error))
        finally:
            client.close()
        opened = target if kind != "folder" else None
        moved_tabs = [target + p[len(path):] for p in open.split(",") if p.startswith(path + "/")] if kind == "folder" else []
        url = _after(open, path, opened, workspace_slug)
        if moved_tabs:
            kept = [p for p in open.split(",") if p and p != path and not p.startswith(path + "/")]
            url = workspace_url([*kept, *moved_tabs], moved_tabs[-1], workspace_slug)
        shown = folder_label(target.rsplit("/", 1)[-1]) if kind == "folder" else file_label(target)
        return go(url, message=f"Renamed to {shown}.")

    @router.post("/files/delete")
    def delete(request: Request, path: str = Form(""), kind: str = Form("file"), slug: str = Form(""),
               open: str = Form("")):
        workspace_slug, target = parse_slug(slug), clean_path(path)
        if target is None:
            return go(workspace_url([], None, workspace_slug), error="Pick a file or folder to delete.")
        client = client_for(settings, current_user(request))
        try:
            client.remove(target, workspace_slug)
        except WorkspaceError as error:
            return go(workspace_url([p for p in open.split(",") if p], None, workspace_slug), error=str(error))
        finally:
            client.close()
        shown = folder_label(target.rsplit("/", 1)[-1]) if kind == "folder" else file_label(target)
        return go(_after(open, target, None, workspace_slug),
                  message=f"Deleted {shown}. It's still in the workspace's history if you need it back.")

    @router.get("/download")
    def download(request: Request, path: str = "", slug: str = "", kind: str = ""):
        workspace_slug, target = parse_slug(slug), clean_path(path)
        if target is None:
            return go(workspace_url([], None, workspace_slug), error="Pick a file or folder to download.")
        client = client_for(settings, current_user(request))
        try:
            if kind == "folder":
                body = folder_zip(target, client.tree(workspace_slug), lambda p: client.file(p, workspace_slug))
                kind_of, name = "application/zip", download_name(target) + ".zip"
            else:
                text = client.file(target, workspace_slug)
                if text is None:
                    return go(workspace_url([], None, workspace_slug), error="That file isn't in your workspace any more.")
                body, kind_of, name = text.encode("utf-8"), media_type(target), download_name(target)
        except WorkspaceError as error:
            return go(workspace_url([], None, workspace_slug), error=str(error))
        finally:
            client.close()
        return Response(body, media_type=kind_of, headers={"Content-Disposition": f'attachment; filename="{name}"',
                                                            "X-Content-Type-Options": "nosniff"})

    def act(request: Request, action, success, slug: str = ""):
        client = client_for(settings, current_user(request))
        target = workspace_url([], None, clean_slug(slug))
        try:
            result = action(client)
        except WorkspaceError as error:
            return go(target, error=str(error))
        finally:
            client.close()
        return go(target, message=success(result))

    @router.post("/init")
    def init(request: Request):
        return act(request, lambda c: c.init(), lambda _r: "Your workspace is ready.")

    @router.post("/push")
    def push(request: Request, slug: str = Form("")):
        return act(request, lambda c: c.push(clean_slug(slug)), lambda r: _sync_note("push", r), slug)

    @router.post("/pull")
    def pull(request: Request, slug: str = Form("")):
        return act(request, lambda c: c.pull(clean_slug(slug)), lambda r: _sync_note("pull", r), slug)

    @router.post("/publish")
    def publish(request: Request, repo_name: str = Form(""), visibility: str = Form("private"), slug: str = Form("")):
        name = clean_repo_name(repo_name)
        if name is None:
            return go(workspace_url([], None, clean_slug(slug)),
                      error="Name the repository with letters, numbers, dots, dashes or underscores.")
        return act(request, lambda c: c.publish(name, visibility != "public", clean_slug(slug)),
                   lambda r: _sync_note("publish", r), slug)

    @router.post("/token")
    def token(request: Request, token: str = Form(""), clear: str = Form("")):
        value = "" if clear else token.strip()
        if not clear and (not value or len(value) > MAX_TOKEN or any(ch.isspace() for ch in value)):
            return go("/workspace", error="Paste a GitHub personal access token.")
        # the token goes to the engine once and is never written to a URL, log or page
        return act(request, lambda c: c.save_token(value),
                   lambda r: "GitHub token saved. Dialo never shows it again." if r.get("set") else "GitHub token removed.")

    @router.post("/ask", response_class=HTMLResponse)
    def ask(request: Request, question: str = Form(""), path: str = Form(""), slug: str = Form(""),
            open: str = Form("")):
        user, file_path, workspace_slug = current_user(request), clean_path(path), clean_slug(slug)
        asked = clean_question(question)
        if asked is None or file_path is None:
            return go(workspace_url([], file_path, workspace_slug), error="Open a file and type a question first.")
        client = client_for(settings, user)
        try:
            content = client.file(file_path, workspace_slug)
        except WorkspaceError as error:
            return go("/workspace", error=str(error))
        finally:
            client.close()
        if content is None:
            return go("/workspace", error="That file isn't in your workspace any more.")
        try:
            with gate.turn(user.id):
                answer = ask_document(service.ask_llm, asked, file_path, content)
        except (RuntimeError, ValueError) as error:
            log.warning("Ask about a workspace file failed: %s", error.__class__.__name__)
            return go(workspace_url([], file_path, workspace_slug), error=ASK_BUSY if str(error) == ASK_BUSY else ASK_FAILED)
        service.store.save_question(user.id, f"workspace:{workspace_slug or ''}:{file_path}", asked, answer.model_dump())
        return view(request, slug=workspace_slug, raw_open=open[:2000], active=file_path, commit="", cpath="",
                    answer=answer, asked=asked)

    clients = lambda user: client_for(settings, user)     # noqa: E731 (resolved at call time)
    router.include_router(manage_router(clients, page))
    router.include_router(people_router(clients, page))
    return router
