"""The Workspace file tree as people read it: folders that fold, names instead of file names
(kg/entities/person/jane-liu.md shows as People › Jane Liu), newest meetings first. The real path is
always one hover away, and nothing here changes what is stored."""
from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import date

MARKDOWN = ("md", "markdown")
SMALL_WORKSPACE = 12                     # at or below this many files every folder starts open
FOLDER_NAMES = {"kg": "Knowledge", "entities": "Entities", "company": "Companies", "companies": "Companies",
                "person": "People", "people": "People", "meeting": "Meetings", "meetings": "Meetings",
                "agents": "Agent setup", "policy": "Policy", "routines": "Routines", "skills": "Skills",
                "uploads": "Uploads", "notes": "Notes", "views": "Views", "deals": "Deals", "accounts": "Accounts"}
NAMED_FOLDERS = {"person", "people", "company", "companies", "accounts", "deals"}   # their files are names: Title Case
OVERVIEW = {"index": "Overview"}
SHORT_WORDS = {"ui", "ai", "api", "crm", "qbr", "faq", "id", "url", "sso", "kpi", "okr", "csv", "pdf", "hr", "it"}
DATED = re.compile(r"(\d{4})-(\d{2})-(\d{2})(?:[-_ ]+(.*))?")
WORD_BREAK = re.compile(r"[-_\s]+")


@dataclass(frozen=True)
class TreeNode:
    name: str
    label: str
    path: str
    folder: bool
    kind: str                                      # folder, note, data, image or file
    children: tuple["TreeNode", ...] = ()
    count: int = 0                                 # files anywhere under a folder


def _words(text: str, title: bool) -> str:
    words = [w for w in WORD_BREAK.split(text) if w]
    shown = [w.upper() if w.lower() in SHORT_WORDS else (w.capitalize() if title or i == 0 else w)
             for i, w in enumerate(words)]
    return " ".join(shown)


def _dated(stem: str) -> tuple[date, str] | None:
    match = DATED.fullmatch(stem)
    if not match:
        return None
    try:
        day = date(int(match.group(1)), int(match.group(2)), int(match.group(3)))
    except ValueError:
        return None
    return day, match.group(4) or ""


def folder_label(name: str) -> str:
    return FOLDER_NAMES.get(name.lower()) or _words(name, title=False)


def file_label(path: str) -> str:
    """jane-liu.md -> Jane Liu (in People), 2026-06-12-acme-intro.md -> 12 Jun 2026 · Acme intro,
    index.md -> Overview. Non-markdown files and ALL-CAPS names (README) keep their own name."""
    parts = path.split("/")
    name, parent = parts[-1], (parts[-2].lower() if len(parts) > 1 else "")
    stem, dot, extension = name.rpartition(".")
    if not dot or extension.lower() not in MARKDOWN or not stem:
        return name
    if stem.isupper():
        return stem
    if stem.lower() in OVERVIEW:
        return OVERVIEW[stem.lower()]
    dated = _dated(stem)
    if dated:
        day, rest = dated
        when = f"{day.day} {day:%b %Y}"
        return f"{when} · {_words(rest, title=False)}" if rest else when
    return _words(stem, title=parent in NAMED_FOLDERS)


def file_kind(name: str) -> str:
    extension = name.rpartition(".")[2].lower()
    if extension in MARKDOWN or extension == "txt":
        return "note"
    if extension in ("json", "csv", "yaml", "yml", "tsx", "ts", "js", "py"):
        return "data"
    return "image" if extension in ("png", "jpg", "jpeg", "gif", "webp", "svg") else "file"


def _file_order(node: TreeNode) -> tuple:
    stem = node.name.rpartition(".")[0].lower()
    dated = _dated(node.name.rpartition(".")[0])
    if stem in ("index", "readme"):
        return (0, 0, node.label.lower())
    if dated:
        return (1, -dated[0].toordinal(), node.label.lower())
    return (2, 0, node.label.lower())


def build_nodes(paths: list[str]) -> tuple[TreeNode, ...]:
    """Folders first (by name people read), then files: overviews, then newest dated notes, then A to Z."""
    root: dict = {}
    for path in paths:
        node = root
        parts = path.split("/")
        for part in parts[:-1]:
            node = node.setdefault(part + "/", {})
        node[parts[-1]] = path
    return _nodes(root, "")


def _nodes(tree: dict, prefix: str) -> tuple[TreeNode, ...]:
    folders = []
    for key in (k for k in tree if k.endswith("/")):
        name = key[:-1]
        children = _nodes(tree[key], prefix + key)
        count = sum(c.count if c.folder else 1 for c in children)
        folders.append(TreeNode(name, folder_label(name), prefix + name, True, "folder", children, count))
    files = [TreeNode(k, file_label(tree[k]), tree[k], False, file_kind(k)) for k in tree if not k.endswith("/")]
    return (*sorted(folders, key=lambda n: n.label.lower()), *sorted(files, key=_file_order))


def open_folders(current: str | None, paths: list[str]) -> set[str]:
    """The folders that start unfolded: every folder of a small workspace, otherwise the open file's."""
    if len(paths) <= SMALL_WORKSPACE:
        return {"/".join(p.split("/")[:i]) for p in paths for i in range(1, len(p.split("/")))}
    parts = (current or "").split("/")[:-1]
    return {"/".join(parts[:i]) for i in range(1, len(parts) + 1)}


def crumbs(path: str) -> list[str]:
    """Where a file is, in names people read: Knowledge › Entities › Companies › Acme Corp."""
    parts = path.split("/")
    return [*(folder_label(p) for p in parts[:-1]), file_label(path)]


def folder_choices(paths: list[str]) -> list[tuple[str, str]]:
    """Every folder in the workspace as (path, name people read), for "create in…" pickers."""
    folders = sorted({"/".join(p.split("/")[:i]) for p in paths for i in range(1, len(p.split("/")))})
    return [(folder, " › ".join(folder_label(part) for part in folder.split("/"))) for folder in folders]
