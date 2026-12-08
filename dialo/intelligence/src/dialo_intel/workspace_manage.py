"""Workspace management, pure parts: input checks for the management forms and uploads, find-a-file across
mounted workspaces, a file's changes, and the rows of the "your workspaces" list.

Everything a person types is checked here before it reaches the engine. Uploads are small text files and
raster images only (never SVG or HTML, which a browser could run), and their bytes must match their type.
"""
from __future__ import annotations

import re
from urllib.parse import urlparse

from dialo_intel.public_hosts import is_public_host

ROLES =("viewer", "contributor", "owner")
ROLE_LABELS = {"viewer": "Can read", "contributor": "Can edit", "owner": "Owner"}
MAX_NAME = 80
MAX_URL = 500
MAX_PURPOSE = 300
MAX_UPLOAD = 2 * 1024 * 1024
MAX_EMAILS = 50
MAX_FOUND = 50
SYSTEM_SLUG = "_system"
REF = re.compile(r"[A-Za-z0-9][A-Za-z0-9._/-]{0,99}")
CODE = re.compile(r"[A-Za-z0-9_-]{20,200}")
INVITE_ID = re.compile(r"[A-Za-z0-9_-]{2,80}")
SUBJECT = re.compile(r"[A-Za-z0-9][A-Za-z0-9._@+-]{0,119}")
EMAIL = re.compile(r"[^@\s,;<>\"']{1,64}@[A-Za-z0-9.-]{1,190}\.[A-Za-z]{2,24}")
TEXT_TYPES = {".md": "text/markdown", ".markdown": "text/markdown", ".txt": "text/plain", ".csv": "text/csv",
              ".json": "application/json"}
IMAGE_TYPES = {".png": ("image/png", (b"\x89PNG\r\n\x1a\n",)), ".jpg": ("image/jpeg", (b"\xff\xd8\xff",)),
               ".jpeg": ("image/jpeg", (b"\xff\xd8\xff",)), ".gif": ("image/gif", (b"GIF87a", b"GIF89a")),
               ".webp": ("image/webp", (b"RIFF",))}
UPLOAD_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9 ._()-]{0,119}")


def clean_name(raw: str | None) -> str | None:
    """A display name: printable, single-spaced, 1-80 characters."""
    text = " ".join("".join(ch for ch in (raw or "") if ch.isprintable()).split())
    return text if 0 < len(text) <= MAX_NAME else None


def clean_purpose(raw: str | None) -> str:
    return " ".join("".join(ch for ch in (raw or "") if ch.isprintable()).split())[:MAX_PURPOSE]


def clean_repo_url(raw: str | None) -> str | None:
    """A plain https link to a repository on a public host: no credentials, ports, spaces or bare hosts, and
    never a private, loopback, metadata or local-only address (the engine fetches it from inside the server)."""
    url = (raw or "").strip()
    if not url or len(url) > MAX_URL or any(ch.isspace() for ch in url) or "\\" in url:
        return None
    parsed = urlparse(url)
    if parsed.scheme != "https" or not parsed.hostname or "@" in parsed.netloc or parsed.port is not None:
        return None
    return url if parsed.path.strip("/") and is_public_host(parsed.hostname) else None


def clean_ref(raw: str | None) -> str | None:
    """A branch, tag or commit; "" means the default branch. None when unusable."""
    ref = (raw or "").strip()
    if not ref:
        return ""
    return ref if REF.fullmatch(ref) and ".." not in ref else None


def clean_code(raw: str | None) -> str | None:
    code = (raw or "").strip()
    return code if CODE.fullmatch(code) else None


def clean_id(raw: str | None) -> str | None:
    value = (raw or "").strip()
    return value if INVITE_ID.fullmatch(value) else None


def clean_subject(raw: str | None) -> str | None:
    value = (raw or "").strip()
    return value if SUBJECT.fullmatch(value) else None


def clean_emails(raw: str | None) -> list[str]:
    """Addresses separated by commas, spaces or lines. Raises ValueError on a bad one or too many."""
    found = [e.strip().lower() for e in re.split(r"[\s,;]+", raw or "") if e.strip()]
    bad = [e for e in found if not EMAIL.fullmatch(e)]
    if bad:
        raise ValueError(f"{bad[0][:60]} isn't an email address.")
    if len(found) > MAX_EMAILS:
        raise ValueError(f"At most {MAX_EMAILS} addresses per invite.")
    return list(dict.fromkeys(found))


def clean_number(raw: str | None, low: int, high: int, default: int) -> int:
    try:
        value = int(str(raw or "").strip() or default)
    except ValueError:
        return default
    return min(high, max(low, value))


def check_upload(name: str, content: bytes, content_type: str) -> tuple[str, str]:
    """(safe file name, content type) for an allowed upload; raises ValueError with a plain reason."""
    base = re.split(r"[\\/]", name or "")[-1].strip()
    if not base or not UPLOAD_NAME.fullmatch(base):
        raise ValueError("Use a simple file name: letters, numbers, spaces, dots and dashes.")
    if len(content) > MAX_UPLOAD:
        raise ValueError("Files can be at most 2 MB.")
    extension = ("." + base.rsplit(".", 1)[-1].lower()) if "." in base else ""
    if extension in TEXT_TYPES:
        try:
            content.decode("utf-8")
        except UnicodeDecodeError as error:
            raise ValueError("Text files must be UTF-8.") from error
        return base, TEXT_TYPES[extension]
    if extension in IMAGE_TYPES:
        kind, magics = IMAGE_TYPES[extension]
        if not any(content.startswith(m) for m in magics) or (extension == ".webp" and content[8:12] != b"WEBP"):
            raise ValueError("That file isn't the image its name says it is.")
        return base, kind
    raise ValueError("Upload markdown, text, CSV or JSON files, or PNG, JPEG, GIF or WebP images.")


def find_files(query: str, trees: dict[str, list[str]], labels: dict[str, str]) -> list[dict]:
    """Files across mounted workspaces: file-name matches first, then path matches."""
    words = (query or "").strip().lower()
    if not words:
        return []
    by_name, by_path = [], []
    for slug, files in trees.items():
        for path in files:
            hit = {"slug": slug, "path": path, "name": path.rsplit("/", 1)[-1], "label": labels.get(slug) or slug}
            if words in hit["name"].lower():
                by_name.append(hit)
            elif words in path.lower():
                by_path.append(hit)
    rank = lambda hit: (hit["name"].lower().find(words), len(hit["path"]))   # noqa: E731
    return (sorted(by_name, key=rank) + sorted(by_path, key=lambda h: len(h["path"])))[:MAX_FOUND]


def file_changes(path: str, git: dict | None) -> dict:
    """Whether the file has uncommitted edits, and the recent commits that touched it."""
    git = git or {}
    edited = next((c.get("kind") or "M" for c in git.get("changes") or [] if c.get("path") == path), None)
    commits = [c for c in git.get("commits") or [] if path in (c.get("files") or [])]
    return {"uncommitted": edited, "commits": commits}


def workspace_rows(attached: dict, active: list[dict], shared: list[dict]) -> list[dict]:
    """One row per workspace: the personal one, the person's other slots, and shared ones."""
    mounted = {m.get("slug") or "" for m in active}
    names = {m.get("slug") or "": m.get("name") for m in active}
    rows = [{"slug": "", "name": names.get("") or "Personal", "primary": True, "mounted": True, "archived": False,
             "shared": False, "role": "owner", "repo": None}]
    for slug, slot in sorted((attached or {}).get("slots", {}).items()):
        if slug == SYSTEM_SLUG:
            continue
        rows.append({"slug": slug, "name": slot.get("name") or names.get(slug) or slug, "primary": False,
                     "mounted": slug in mounted and not slot.get("archived"), "archived": bool(slot.get("archived")),
                     "shared": False, "role": "owner", "repo": slot.get("repo")})
    for membership in shared:
        workspace_id = str(membership.get("workspace_id") or "")
        if workspace_id and all(r["slug"] != workspace_id for r in rows):
            rows.append({"slug": workspace_id, "name": names.get(workspace_id) or workspace_id, "primary": False,
                         "mounted": workspace_id in mounted, "archived": False, "shared": True,
                         "role": membership.get("role") or "viewer", "repo": None})
    return rows
