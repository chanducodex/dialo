"""Downloading from a workspace: one file as itself, or a folder as a zip of the notes in it. Names in the
download header are plain ASCII (the browser shows them as the file name), and a folder zip is capped so a
huge folder can't tie up the server."""
from __future__ import annotations

import io
import re
import zipfile
from typing import Callable

MAX_ZIP_FILES = 300
MAX_ZIP_BYTES = 25_000_000
TYPES = {"md": "text/markdown; charset=utf-8", "markdown": "text/markdown; charset=utf-8",
         "txt": "text/plain; charset=utf-8", "csv": "text/csv; charset=utf-8", "json": "application/json"}
UNSAFE = re.compile(r"[^A-Za-z0-9._-]+")


def download_name(path: str) -> str:
    name = UNSAFE.sub("-", path.rstrip("/").rsplit("/", 1)[-1]).strip("-.")
    return name or "download"


def media_type(path: str) -> str:
    return TYPES.get(path.rsplit(".", 1)[-1].lower(), "text/plain; charset=utf-8")


def folder_zip(folder: str, files: list[str], read: Callable[[str], str | None]) -> bytes:
    """A zip of the readable files under `folder`, paths kept from the workspace root."""
    buffer, total = io.BytesIO(), 0
    with zipfile.ZipFile(buffer, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        for path in [f for f in files if f.startswith(folder + "/")][:MAX_ZIP_FILES]:
            text = read(path)
            if text is None:
                continue
            data = text.encode("utf-8")
            total += len(data)
            if total > MAX_ZIP_BYTES:
                break
            archive.writestr(path, data)
    return buffer.getvalue()
