"""What the Workspace page shows: the file tree, open files as tabs, safely rendered markdown with
[[wikilinks]], frontmatter, and git diffs.

Markdown comes from the workspace (written by people and by the engine's agent), so it is untrusted:
everything is HTML-escaped first, and only a small allow-list of markdown is turned back into tags.
Links must be http(s); [[wikilinks]] become links only when they resolve to a file in this workspace.
"""
from __future__ import annotations

import html
import re
from dataclasses import dataclass
from urllib.parse import urlencode

from markupsafe import Markup, escape

from dialo_intel.workspace_client import clean_path

MAX_TABS = 8
MAX_DIFF_LINES = 4000
MARKDOWN = (".md", ".markdown")
FRONTMATTER = re.compile(r"\A---\n(.*?)\n---\n?(.*)\Z", re.S)
WIKILINK = re.compile(r"\[\[([^\]|\n]+)(?:\|([^\]\n]+))?\]\]")
LINK = re.compile(r"\[([^\]\n]+)\]\((https?://[^\s)\"'<>]+)\)")
BOLD = re.compile(r"\*\*(.+?)\*\*|(?<![\w/])__(?!\s)(.+?)(?<!\s)__(?!\w)")
ITALIC = re.compile(r"(?<![*\w])\*(?!\s)(.+?)(?<!\s)\*(?![*\w])|(?<![\w/])_(?![\s_])(.+?)(?<![\s_])_(?!\w)")
TAG = re.compile(r"(<[^>]*>)")
CODE = re.compile(r"`([^`\n]*)`")
HELD = "\x00"                                            # marks a set-aside code span; never in shown text
HELD_AT = re.compile(r"\x00(\d+)\x00")


@dataclass(frozen=True)
class TreeRow:
    name: str
    path: str
    depth: int
    folder: bool


@dataclass(frozen=True)
class Tab:
    path: str
    name: str
    active: bool
    url: str
    close_url: str


def workspace_url(open_list: list[str], active: str | None, slug: str | None = None) -> str:
    query = {"open": ",".join(open_list)} if open_list else {}
    if active:
        query["f"] = active
    if slug:
        query["slug"] = slug
    return "/workspace" + ("?" + urlencode(query) if query else "")


# ---- the tree --------------------------------------------------------------------------------------
def build_tree(paths: list[str]) -> list[TreeRow]:
    """Folders first, then files, alphabetically at every level."""
    root: dict = {}
    for path in sorted(paths):
        node = root
        parts = path.split("/")
        for part in parts[:-1]:
            node = node.setdefault(part + "/", {})
        node[parts[-1]] = path
    rows: list[TreeRow] = []

    def walk(node: dict, depth: int, prefix: str) -> None:
        folders = sorted(k for k in node if k.endswith("/"))
        files = sorted(k for k in node if not k.endswith("/"))
        for folder in folders:
            rows.append(TreeRow(folder[:-1], prefix + folder[:-1], depth, True))
            walk(node[folder], depth + 1, prefix + folder)
        rows.extend(TreeRow(name, node[name], depth, False) for name in files)

    walk(root, 0, "")
    return rows


# ---- tabs ------------------------------------------------------------------------------------------
def tabs(raw_open: str | None, active: str | None, files: list[str], slug: str | None = None) -> list[Tab]:
    known = set(files)
    wanted: list[str] = []
    for raw in (raw_open or "").split(","):
        path = clean_path(raw)
        if path and path in known and path not in wanted:
            wanted.append(path)
    current = clean_path(active)
    current = current if current in known else (wanted[-1] if wanted else None)
    if current and current not in wanted:
        wanted.append(current)
    while len(wanted) > MAX_TABS:
        wanted.remove(next(p for p in wanted if p != current))
    shown = []
    for index, path in enumerate(wanted):
        others = [p for p in wanted if p != path]
        if path != current:
            after = current                              # closing another tab keeps this one open
        else:                                            # closing the open one opens its neighbour
            after = wanted[index - 1] if index > 0 else (wanted[index + 1] if index + 1 < len(wanted) else None)
        shown.append(Tab(path=path, name=path.rsplit("/", 1)[-1], active=path == current,
                         url=workspace_url(wanted, path, slug), close_url=workspace_url(others, after, slug)))
    return shown


# ---- markdown ----------------------------------------------------------------------------------------
def parse_frontmatter(text: str) -> tuple[list[tuple[str, str]], str]:
    normal = (text or "").replace("\r\n", "\n")
    match = FRONTMATTER.match(normal)
    if not match:
        return [], normal
    meta = []
    for line in match.group(1).split("\n"):
        key, sep, value = line.partition(":")
        if sep and key.strip():
            meta.append((key.strip(), value.strip()))
    return meta, match.group(2)


def resolve_wikilink(target: str, files: list[str]) -> str | None:
    """[[jane-liu]], [[company/acme-corp]] or [[README]] -> the file it names, or None."""
    name = (target or "").strip()
    if not name or name.startswith("/") or ".." in name.split("/"):
        return None
    slug = re.sub(r"[^a-z0-9/]+", "-", name.lower()).strip("-")     # [[Jane Liu]] -> jane-liu.md
    for wanted in dict.fromkeys((name, slug)):
        for candidate in (wanted, wanted + ".md"):
            if candidate in files:
                return candidate
        matches = [f for f in files if f.endswith("/" + wanted) or f.endswith("/" + wanted + ".md")]
        if matches:
            return min(matches, key=len)
    return None


def _inline(raw: str, files: list[str], open_list: list[str], slug: str | None) -> str:
    """One line of markdown. Code spans are set aside first (shown exactly as typed), so emphasis can run
    across them: _see `kg/` for more_ is one italic phrase with code inside."""
    codes: list[str] = []

    def hold(match: re.Match) -> str:
        codes.append(f"<code>{escape(match.group(1))}</code>")
        return f"{HELD}{len(codes) - 1}{HELD}"

    def wiki(match: re.Match) -> str:
        target = html.unescape(match.group(1))
        label = match.group(2) or match.group(1)
        found = resolve_wikilink(target, files)
        if found is None:
            return f'<span class="wikilink missing" title="No such file">{label}</span>'
        tabs_after = [*[p for p in open_list if p != found], found]
        return f'<a class="wikilink" href="{escape(workspace_url(tabs_after, found, slug))}">{label}</a>'

    text = str(escape(CODE.sub(hold, raw.replace(HELD, ""))))
    text = WIKILINK.sub(wiki, text)
    text = LINK.sub(r'<a href="\2" rel="noopener noreferrer" target="_blank">\1</a>', text)
    return HELD_AT.sub(lambda m: codes[int(m.group(1))], _emphasis(text))


def _emphasis(text: str) -> str:
    """**bold**, __bold__, *italic* and _italic_, only in the words, never inside a tag (a link's address can hold
    underscores). Underscores inside a word (meeting_ui.md, snake_case) stay as typed."""
    def words(part: str) -> str:
        part = BOLD.sub(lambda m: f"<strong>{m.group(1) or m.group(2)}</strong>", part)
        return ITALIC.sub(lambda m: f"<em>{m.group(1) or m.group(2)}</em>", part)

    return "".join(part if TAG.fullmatch(part) else words(part) for part in TAG.split(text))


def _block(line: str):
    """(kind, level or None, text) for one markdown line."""
    if match := re.match(r"(#{1,6})\s+(.*)", line):
        return "h", len(match.group(1)), match.group(2)
    if re.fullmatch(r"\s*(-{3,}|\*{3,}|_{3,})\s*", line):
        return "hr", None, ""
    if match := re.match(r"\s*[-*+]\s+(?:\[[ xX]\]\s+)?(.*)", line):
        return "ul", None, match.group(1)
    if match := re.match(r"\s*\d+[.)]\s+(.*)", line):
        return "ol", None, match.group(1)
    if match := re.match(r">\s?(.*)", line):
        return "quote", None, match.group(1)
    return ("blank", None, "") if not line.strip() else ("p", None, line.strip())


def render_markdown(text: str, files: list[str], open_list: list[str] = (), slug: str | None = None) -> Markup:
    open_list = list(open_list)
    out: list[str] = []
    para: list[str] = []
    listing: str | None = None
    lines = (text or "").replace("\r\n", "\n").split("\n")
    inline = lambda value: _inline(value, files, open_list, slug)   # noqa: E731

    def close() -> None:
        nonlocal listing
        if para:
            out.append(f"<p>{inline(' '.join(para))}</p>")
            para.clear()
        if listing:
            out.append(f"</{listing}>")
            listing = None

    index = 0
    while index < len(lines):
        line = lines[index]
        if line.strip().startswith("```"):
            close()
            code = []
            index += 1
            while index < len(lines) and not lines[index].strip().startswith("```"):
                code.append(lines[index])
                index += 1
            out.append(f"<pre><code>{escape(chr(10).join(code))}</code></pre>")
        else:
            kind, level, value = _block(line)
            if kind in ("ul", "ol"):
                if para or listing != kind:
                    close()
                    out.append(f"<{kind}>")
                    listing = kind
                out.append(f"<li>{inline(value)}</li>")
            elif kind == "p":
                if listing:
                    close()
                para.append(value)
            else:
                close()
                if kind == "h":
                    tag = min(level + 1, 6)                 # the page's own title is the H1: a note's "#" is an H2 that looks as an H1 did
                    out.append(f'<h{tag} class="md-h{level}">{inline(value)}</h{tag}>')
                elif kind == "hr":
                    out.append("<hr>")
                elif kind == "quote":                   # every > line in a row is one quote, with its own paragraphs
                    quoted = [value]
                    while index + 1 < len(lines) and _block(lines[index + 1])[0] == "quote":
                        index += 1
                        quoted.append(_block(lines[index])[2])
                    out.append(f"<blockquote>{render_markdown(chr(10).join(quoted), files, open_list, slug)}"
                               "</blockquote>")
        index += 1
    close()
    return Markup("\n".join(out))


def render_file(path: str, content: str, files: list[str], open_list: list[str], slug: str | None = None):
    """(frontmatter, body HTML) for a markdown file; ([], a code block) for anything else."""
    if path.lower().endswith(MARKDOWN):
        meta, body = parse_frontmatter(content)
        return meta, render_markdown(body, files, open_list, slug)
    return [], Markup(f"<pre><code>{escape(content)}</code></pre>")


# ---- diffs -----------------------------------------------------------------------------------------
def diff_lines(diff: str) -> list[tuple[str, str]]:
    rows = []
    for line in (diff or "").split("\n")[:MAX_DIFF_LINES]:
        if line.startswith(("diff ", "index ", "--- ", "+++ ", "new file", "deleted file", "commit ")):
            rows.append(("head", line))
        elif line.startswith("@@"):
            rows.append(("hunk", line))
        elif line.startswith("+"):
            rows.append(("add", line))
        elif line.startswith("-"):
            rows.append(("del", line))
        else:
            rows.append(("ctx", line))
    return rows
