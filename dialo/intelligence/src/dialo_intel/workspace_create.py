"""Making new files and folders in a workspace, the way an editor does. A name typed as words becomes a file
name (Jane Doe -> jane-doe.md), markdown is the default, and a new note starts with its title plus the
details a person, company or meeting note needs in those folders. A new folder is made with an Overview
note in it, because git keeps files, not empty folders. Every result is checked with the same path rules as
reading; the engine checks again before it writes."""
from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import date

from dialo_intel.workspace_client import clean_path
from dialo_intel.workspace_tree import file_label, folder_label

EXTENSIONS = (".md", ".markdown", ".txt", ".csv", ".json")
MAX_BYTES = 1_000_000
MAX_NAME = 120
SEGMENT = re.compile(r"[\w][\w .,'()&+-]*")
EXTENSION = re.compile(r"\.([A-Za-z]{1,8})$")
KINDS = {"person": "person", "people": "person", "company": "company", "companies": "company",
         "accounts": "company", "meeting": "meeting", "meetings": "meeting"}
BAD_NAME = "Use letters, numbers, spaces, dots and dashes for the name."
BAD_TYPE = "Dialo can create notes (.md), text (.txt), CSV (.csv) and JSON (.json) files."


@dataclass(frozen=True)
class NewFile:
    path: str
    content: str


def _segment(raw: str) -> str | None:
    """One folder or file name as typed -> as stored. Words with spaces become lower-case-with-dashes."""
    text = " ".join(raw.split())
    if not text or text.startswith(".") or not SEGMENT.fullmatch(text):
        return None
    return text.lower().replace(" ", "-") if " " in text else text


def _name(raw: str) -> list[str] | str:
    typed = (raw or "").strip().strip("/")
    if not typed:
        return "Type a name."
    if len(typed) > MAX_NAME:
        return f"Keep the name under {MAX_NAME} characters."
    parts = [_segment(part) for part in typed.split("/")]
    return BAD_NAME if any(part is None for part in parts) else parts


def _within(folder: str, parts: list[str]) -> str | None:
    base = (folder or "").strip().strip("/")
    if base and clean_path(base) is None:
        return None
    return clean_path("/".join([base, *parts]) if base else "/".join(parts))


def starter(path: str, today: date) -> str:
    """The first lines of a new note: its title, and the details its folder's notes carry."""
    title = file_label(path)
    parent = path.split("/")[-2].lower() if "/" in path else ""
    kind = KINDS.get(parent)
    if kind == "meeting":
        return f"---\ntype: meeting\ndate: {today.isoformat()}\n---\n# {title}\n\n"
    if kind:
        return f"---\ntype: {kind}\nname: {title}\n---\n# {title}\n\n"
    return f"# {title}\n\n"


def new_file(folder: str, name: str, content: str, today: date) -> NewFile | str:
    """The file to create, or the reason it can't be."""
    parts = _name(name)
    if isinstance(parts, str):
        return parts
    parts = [*(part.lower() for part in parts[:-1]), parts[-1]]          # folders are lower case, like the rest
    match = EXTENSION.search(parts[-1])
    extension = ("." + match.group(1).lower()) if match else ""
    if extension and extension not in EXTENSIONS and not extension[1:].isdigit():
        return BAD_TYPE
    if extension not in EXTENSIONS:
        parts = [*parts[:-1], parts[-1] + ".md"]
    path = _within(folder, parts)
    if path is None:
        return BAD_NAME
    text = (content or "").replace("\r\n", "\n")
    if len(text.encode("utf-8")) > MAX_BYTES:
        return "That text is too long for one file (1 MB at most)."
    if not text.strip():
        text = starter(path, today) if path.lower().endswith((".md", ".markdown")) else ""
    elif not text.endswith("\n"):
        text += "\n"
    return NewFile(path, text)


def new_folder(parent: str, name: str, today: date) -> NewFile | str:
    """A new folder, made by creating its Overview note (index.md)."""
    parts = _name(name)
    if isinstance(parts, str):
        return parts
    path = _within(parent, [*(part.lower() for part in parts), "index.md"])
    if path is None:
        return BAD_NAME
    return NewFile(path, f"# {folder_label(parts[-1])}\n\n")


def renamed(source: str, kind: str, folder: str, name: str) -> str:
    """Where a file or folder ends up when it's renamed or moved, with the same name rules as creating it.
    A file keeps its own ending unless a new allowed one is typed. Returns the new path, or why it can't be:
    a reason never contains a slash, a path always lands inside the workspace."""
    parts = _name(name)
    if isinstance(parts, str):
        return parts
    if kind == "folder":
        target = _within(folder, [part.lower() for part in parts])
        if target and (target == source or target.startswith(source + "/")):
            return "A folder can't move into itself." if target != source else "That's already its name."
    else:
        parts = [*(part.lower() for part in parts[:-1]), parts[-1]]
        match = EXTENSION.search(parts[-1])
        extension = ("." + match.group(1).lower()) if match else ""
        if extension and extension not in EXTENSIONS:
            return BAD_TYPE
        if not extension:
            own = source.rsplit(".", 1)[-1] if "." in source.rsplit("/", 1)[-1] else "md"
            parts = [*parts[:-1], f"{parts[-1]}.{own}"]
        target = _within(folder, parts)
        if target == source:
            return "That's already its name."
    return target if target else BAD_NAME
