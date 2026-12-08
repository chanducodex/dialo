"""The person's workspace in the meeting engine: a git repository of markdown notes (people, companies,
meetings, skills) that the engine's agent keeps up to date.

Reached through the engine gateway under /agent/workspace/*, with the person's own key (scopes bot,tx).
The engine resolves the key to its account, so nobody can read another account's workspace through
this. GitHub tokens are write-only: the engine stores them and only ever says whether one is saved.
"""
from __future__ import annotations

import logging
import re

import httpx

log = logging.getLogger("dialo.workspace")
MAX_PATH = 300
SLUG = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,79}")
SHA = re.compile(r"[0-9a-f]{4,40}")
REPO_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,99}")
MAX_TOKEN = 400
ENGINE_AGENT = re.compile(r"vexa(?:[\s_-]*agent)?", re.IGNORECASE)     # the engine's agent commits under this name
ENGINE_NAME = re.compile(r"vexa", re.IGNORECASE)                         # any other engine identity (vexa-platform, ...)
AGENT_NAME = "Dialo agent"
CREATE_REFUSED = {409: "Something with that name is already there. Pick another name.",
                  403: "You can read this workspace but can't change its files.",
                  413: "That text is too long for one file (1 MB at most)."}
PLATFORM_NAME = "Dialo"


class WorkspaceError(RuntimeError):
    """A refused or failed workspace call; `status` is the HTTP status (None when unreachable)."""

    def __init__(self, message: str, status: int | None = None) -> None:
        super().__init__(message)
        self.status = status


def shown_author(name: object) -> str:
    """A commit author as people see it: the engine's own agent is the Dialo agent, and any other engine identity
    (vexa-platform, a bot account) is Dialo. The engine's name never reaches the page."""
    text = str(name or "").strip()
    if ENGINE_AGENT.fullmatch(text):
        return AGENT_NAME
    return PLATFORM_NAME if ENGINE_NAME.search(text) else text


def _with_author(commit: object) -> object:
    if isinstance(commit, dict) and "author" in commit:
        return {**commit, "author": shown_author(commit.get("author"))}
    return commit


def clean_path(raw: str | None) -> str | None:
    """A relative file path inside the workspace, or None. No '..', no absolute or drive paths, no hidden
    segments (.git and friends), no control characters, at most 300 characters."""
    path = (raw or "").strip()
    if not path or len(path) > MAX_PATH or "\\" in path or ":" in path or path.startswith("/"):
        return None
    if any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in path):
        return None
    parts = path.split("/")
    if any(not part or part.startswith(".") for part in parts):
        return None
    return path


def clean_slug(raw: str | None) -> str | None:
    slug = (raw or "").strip()
    return slug if SLUG.fullmatch(slug) else None


def clean_sha(raw: str | None) -> str | None:
    sha = (raw or "").strip().lower()
    return sha if SHA.fullmatch(sha) else None


def clean_repo_name(raw: str | None) -> str | None:
    name = (raw or "").strip()
    return name if REPO_NAME.fullmatch(name) and not name.endswith(".git") else None


def _plain(detail) -> str:
    """The engine's error text, kept short. Engine errors about GitHub are already token-redacted."""
    text = detail if isinstance(detail, str) else ""
    return " ".join(text.split())[:240]


class WorkspaceClient:
    def __init__(self, base_url: str, api_key: str, client: httpx.Client | None = None) -> None:
        self._client = client or httpx.Client(base_url=base_url, timeout=60, headers={"X-API-Key": api_key})

    def close(self) -> None:
        self._client.close()

    def _call(self, method: str, path: str, *, params: dict | None = None, body: dict | None = None) -> dict:
        query = {k: v for k, v in (params or {}).items() if v not in (None, "")}
        try:
            response = self._client.request(method, f"/agent/workspace{path}", params=query, json=body)
        except httpx.HTTPError as error:
            raise WorkspaceError("Cannot reach the workspace service. Is the meeting engine up?") from error
        if response.status_code >= 400:
            log.warning("%s /agent/workspace%s -> %s", method, path, response.status_code)   # status only
            try:
                detail = response.json().get("detail")
            except ValueError:
                detail = ""
            raise WorkspaceError(_plain(detail) or f"The workspace service refused that ({response.status_code}).",
                                 response.status_code)
        try:
            payload = response.json()
        except ValueError as error:
            raise WorkspaceError("The workspace service returned something that isn't JSON.") from error
        return payload if isinstance(payload, dict) else {}

    # ---- reading ---------------------------------------------------------------------------------
    def tree(self, slug: str | None = None, hidden: bool = False) -> list[str]:
        files = self._call("GET", "/tree", params={"slug": slug, "hidden": "true" if hidden else None}).get("files")
        return [f for f in files or [] if isinstance(f, str)]

    def file(self, path: str, slug: str | None = None) -> str | None:
        try:
            content = self._call("GET", "/file", params={"path": path, "slug": slug}).get("content")
        except WorkspaceError as error:
            if error.status == 404:
                return None
            raise
        return content if isinstance(content, str) else ""

    def git(self, slug: str | None = None) -> dict:
        state = self._call("GET", "/git", params={"slug": slug})
        return {"branch": state.get("branch") or "", "changes": list(state.get("changes") or []),
                "commits": [_with_author(c) for c in state.get("commits") or []]}

    def show(self, sha: str, path: str | None = None, slug: str | None = None) -> dict:
        return _with_author(self._call("GET", "/git/show", params={"sha": sha, "path": path, "slug": slug}))

    def remote(self, slug: str | None = None) -> dict:
        return self._call("GET", "/git-remote-status", params={"slug": slug})

    def active(self) -> list[dict]:
        return [m for m in self._call("GET", "/active").get("active") or [] if isinstance(m, dict)]

    def token_status(self) -> dict:
        """Only whether a token is saved; the masked hint the engine also returns is dropped."""
        return {"set": bool(self._call("GET", "/git-token").get("set"))}

    # ---- changing ----------------------------------------------------------------------------------
    def save_token(self, token: str) -> dict:
        """Save the person's GitHub token (empty clears it). The value is never read back."""
        return {"set": bool(self._call("POST", "/git-token", body={"token": token[:MAX_TOKEN]}).get("set"))}

    def init(self) -> dict:
        return self._call("POST", "/init")

    def push(self, slug: str | None = None) -> dict:
        return self._call("POST", "/push", body={"slug": slug})

    def pull(self, slug: str | None = None) -> dict:
        return self._call("POST", "/pull", body={"slug": slug})

    def publish(self, repo_name: str, private: bool = True, slug: str | None = None) -> dict:
        return self._call("POST", "/publish", body={"repo_name": repo_name, "private": private, "slug": slug})


    # ---- managing workspaces (own slots and shared memberships) --------------------------------------
    def attached(self) -> dict:
        """The person's own slots ({slug: {repo, ref, name, archived}}), the active slug and the active set."""
        state = self._call("GET", "/attached")
        slots = state.get("slots") if isinstance(state.get("slots"), dict) else {}
        return {"slots": {str(k): v for k, v in slots.items() if isinstance(v, dict)},
                "active_set": [s for s in state.get("active_set") or [] if isinstance(s, str)],
                "published_url": state.get("published_url") or None}

    def shared(self) -> list[dict]:
        """The shared workspaces the person is a member of: [{workspace_id, role, ...}]."""
        return [m for m in self._call("GET", "/shared").get("memberships") or [] if isinstance(m, dict)]

    def new(self, name: str | None = None) -> dict:
        return self._call("POST", "/new", body={"name": name or None})

    def attach(self, repo: str, ref: str | None = None, token: str | None = None) -> dict:
        """Clone a git repository as another workspace. The token is used for this clone only."""
        return self._call("POST", "/activate", body={"repo": repo, "ref": ref or None, "token": token or None})

    def mount(self, slug: str, on: bool) -> dict:
        return self._call("POST", "/activate" if on else "/deactivate", body={"slug": slug})

    def mount_shared(self, workspace_id: str, on: bool) -> dict:
        return self._call("POST", f"/shared/{workspace_id}/active", body={"active": bool(on)})

    def rename(self, slug: str, name: str) -> dict:
        return self._call("POST", "/rename", body={"slug": slug, "name": name})

    def archive(self, slug: str, archived: bool) -> dict:
        return self._call("POST", f"/{slug}/archive", body={"archived": bool(archived)})

    def delete(self, slug: str) -> dict:
        return self._call("DELETE", f"/{slug}")

    def purpose(self, slug: str | None = None) -> str:
        value = self._call("GET", "/purpose", params={"slug": slug}).get("purpose")
        return value if isinstance(value, str) else ""

    def set_purpose(self, purpose: str, slug: str | None = None) -> str:
        value = self._call("POST", "/purpose", body={"slug": slug, "purpose": purpose}).get("purpose")
        return value if isinstance(value, str) else ""

    def share(self, slug: str) -> str:
        """Make one of the person's own workspaces shareable; returns its shared workspace id."""
        return str(self._call("POST", f"/{slug}/share-enable").get("workspace_id") or "")

    def unshare(self, workspace_id: str) -> dict:
        return self._call("POST", f"/{workspace_id}/unshare")

    def leave(self, workspace_id: str) -> dict:
        return self._call("POST", f"/{workspace_id}/leave")

    def members(self, workspace_id: str) -> list[dict]:
        rows = self._call("GET", "/members", params={"workspace_id": workspace_id}).get("members")
        return [m for m in rows or [] if isinstance(m, dict)]

    def remove_member(self, workspace_id: str, subject: str) -> dict:
        return self._call("DELETE", f"/members/{subject}", params={"workspace_id": workspace_id})

    def set_role(self, workspace_id: str, subject: str, role: str) -> dict:
        return self._call("POST", f"/members/{subject}/role", params={"workspace_id": workspace_id},
                          body={"role": role})

    def invites(self, workspace_id: str) -> list[dict]:
        rows = self._call("GET", "/invites", params={"workspace_id": workspace_id}).get("invites")
        return [i for i in rows or [] if isinstance(i, dict)]

    def mint_invite(self, workspace_id: str, expires_in_sec: int, max_uses: int, emails: list[str]) -> dict:
        """A one-time invite code (returned once). With emails it is restricted to those addresses."""
        return self._call("POST", "/invites", body={
            "workspace_id": workspace_id, "role": "contributor", "expires_in_sec": int(expires_in_sec),
            "max_uses": int(max_uses), "mode": "restricted" if emails else "open",
            "allowed_emails": list(emails) or None})

    def revoke_invite(self, workspace_id: str, invite_id: str) -> dict:
        return self._call("DELETE", f"/invites/{invite_id}", params={"workspace_id": workspace_id})

    def preview_invite(self, code: str) -> dict | None:
        try:
            return self._call("GET", "/invites/preview", params={"token": code})
        except WorkspaceError as error:
            if error.status == 404:
                return None
            raise

    def accept_invite(self, code: str) -> dict:
        return self._call("POST", "/invites/accept", body={"token": code})

    def _change(self, path: str, body: dict, doing: str = "Changing") -> dict:
        """A change to the person's files (create, move, delete): the engine commits it as them. Refusals are
        put in plain words; a 404 the engine didn't explain means it doesn't offer this change yet."""
        try:
            return self._call("POST", path, body=body)
        except WorkspaceError as error:
            if error.status in (404, 405) and str(error) in ("Not Found", "Method Not Allowed", ""):
                raise WorkspaceError(f"{doing} files needs the latest meeting engine update, which isn't installed yet. "
                                     "Nothing was changed.", error.status) from error
            if error.status == 404:
                raise WorkspaceError("That file or folder isn't there any more.", 404) from error
            raise WorkspaceError(CREATE_REFUSED.get(error.status, str(error)), error.status) from error

    def create_file(self, path: str, content: str, slug: str | None = None, create_only: bool = True) -> dict:
        """Write a text file into one of the person's workspaces."""
        return self._change("/file", {"path": path, "content": content, "slug": slug, "create_only": create_only}, "Creating")

    def move(self, source: str, target: str, slug: str | None = None) -> dict:
        """Rename or move a file or a folder (with everything in it)."""
        return self._change("/file/move", {"from": source, "to": target, "slug": slug}, "Renaming")

    def remove(self, path: str, slug: str | None = None) -> dict:
        """Delete a file or a folder; it stays in the workspace's git history."""
        return self._change("/file/delete", {"path": path, "slug": slug}, "Deleting")

    def upload(self, name: str, content: bytes, content_type: str) -> dict:
        """Add a file to the person's own workspace (the engine stores it under uploads/)."""
        try:
            response = self._client.post("/agent/workspace/upload", files={"files": (name, content, content_type)})
        except httpx.HTTPError as error:
            raise WorkspaceError("Cannot reach the workspace service. Is the meeting engine up?") from error
        if response.status_code >= 400:
            log.warning("POST /agent/workspace/upload -> %s", response.status_code)
            raise WorkspaceError(f"The workspace service refused that file ({response.status_code}).",
                                 response.status_code)
        files = (response.json() or {}).get("files") or []
        return files[0] if files and isinstance(files[0], dict) else {}


def client_for_key(base_url: str, api_key: str) -> WorkspaceClient:
    if not api_key:
        raise WorkspaceError("This account has no meeting access. Sign out and in again.")
    return WorkspaceClient(base_url, api_key)
