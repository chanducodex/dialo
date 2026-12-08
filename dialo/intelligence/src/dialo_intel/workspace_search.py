"""Search a person's workspaces: file names first, then the words inside their notes, each content hit
with a short snippet and the matched words marked. Notes are untrusted text, so every snippet is escaped
before <mark> goes in. The engine has no search of its own, so notes are read one by one, within a time
and file budget; when the budget runs out the page says the search was partial."""
from __future__ import annotations

import re
import time
from dataclasses import dataclass, field
from typing import Callable

from markupsafe import Markup, escape

from dialo_intel.workspace_manage import MAX_FOUND, find_files
from dialo_intel.workspace_tree import file_label

TEXT_FILES = (".md", ".markdown", ".txt", ".csv", ".json")
MAX_SCANNED = 400
BUDGET_S = 4.0
AROUND = 70                                      # characters of context either side of the first match
MAX_TEXT = 200_000
NOISE = re.compile(r"(\[\[|\]\]|^#+\s*|^>\s?|\*\*|`)", re.M)


@dataclass(frozen=True)
class Found:
    hits: list[dict] = field(default_factory=list)
    scanned: int = 0
    total: int = 0
    complete: bool = True


def words_of(query: str) -> list[str]:
    return [w for w in dict.fromkeys((query or "").lower().split()) if w]


def mark(text: str, words: list[str]) -> Markup:
    """The text, escaped, with each searched word wrapped in <mark>."""
    if not words:
        return Markup(escape(text))
    pattern = re.compile("|".join(re.escape(w) for w in sorted(words, key=len, reverse=True)), re.IGNORECASE)
    pieces, last = [], 0
    for match in pattern.finditer(text):                # escape around the matches, never across them
        pieces += [str(escape(text[last:match.start()])), f"<mark>{escape(match.group(0))}</mark>"]
        last = match.end()
    return Markup("".join([*pieces, str(escape(text[last:]))]))


def snippet(text: str, words: list[str]) -> Markup:
    plain = " ".join(NOISE.sub("", text).split())
    lowered = plain.lower()
    first = min((i for i in (lowered.find(w) for w in words) if i >= 0), default=0)
    start, end = max(0, first - AROUND), min(len(plain), first + AROUND * 2)
    piece = ("…" if start else "") + plain[start:end].strip() + ("…" if end < len(plain) else "")
    return mark(piece, words)


def search_files(query: str, trees: dict[str, list[str]], read: Callable[[str, str | None], str | None],
                 labels: dict[str, str], *, budget_s: float = BUDGET_S, clock=time.monotonic) -> Found:
    """`trees` maps a workspace slug ("" for the personal one) to its files; `read(path, slug)` gives a file."""
    words = words_of(query)
    if not words:
        return Found()
    by_name = [{**hit, "title": file_label(hit["path"]), "where": "name", "snippet": None}
               for hit in find_files(query, trees, labels)]
    seen = {(h["slug"], h["path"]) for h in by_name}
    readable = [(slug, path) for slug, files in trees.items() for path in files
                if path.lower().endswith(TEXT_FILES) and (slug, path) not in seen]
    started, scanned, by_content = clock(), 0, []
    for slug, path in readable:
        if scanned >= MAX_SCANNED or clock() - started > budget_s or len(by_name) + len(by_content) >= MAX_FOUND:
            break
        scanned += 1
        text = (read(path, slug or None) or "")[:MAX_TEXT]
        lowered = text.lower()
        if all(w in lowered for w in words):
            by_content.append({"slug": slug, "path": path, "name": path.rsplit("/", 1)[-1], "title": file_label(path),
                               "label": labels.get(slug) or slug, "where": "content", "snippet": snippet(text, words)})
    return Found(hits=(by_name + by_content)[:MAX_FOUND], scanned=scanned, total=len(readable),
                 complete=scanned == len(readable))
