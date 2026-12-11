"""How Chat shows a conversation: Dialo's answers as a safe subset of Markdown, its quotes as chips that open the
moment in the meeting, the meetings cited so far, and the list of chats grouped by how recent they are.

Answers are written by Claude from meeting material, so they are untrusted: everything is HTML-escaped first and
only paragraphs, headings, lists, quotes, tables, code, bold, italics and links are turned back into tags. Only a
link to a page of Dialo itself (/meetings/6) can be clicked. A link to another site shows as its words followed by
the domain it really goes to, as plain text without its query string ("pricing (evil.example)"), so a planted link
can neither pass as Dialo's nor carry data out in one click; any other link is dropped and its words stay. This one
renderer serves every place Dialo shows an answer: Chat, Quick ask, a meeting's and an account's Ask, Workspace Ask
and routine results.
"""
from __future__ import annotations

import html
import re
from dataclasses import dataclass
from datetime import datetime

from markupsafe import Markup, escape

from dialo_intel.chat_store import Chat, Message
from dialo_intel.untrusted_links import words_and_domain

LINK = re.compile(r"\[([^\]\n]+)\]\(((?:[^()\s]|\([^()\s]*\))*)\)")      # one level of (...) inside the address
WEB = re.compile(r"https?://[^/\s]+(?:/\S*)?", re.I)
BOLD = re.compile(r"\*\*(?=\S)(.+?)(?<=\S)\*\*")
ITALIC = re.compile(r"(?<![*\w])\*(?=[^\s*])(.+?)(?<=[^\s*])\*(?![*\w])")
HEADING = re.compile(r"\s{0,3}#{1,6}\s+(.*?)\s*#*\s*")
RULE = re.compile(r"\s{0,3}([-*_])(?:\s*\1){2,}\s*")
BULLET = re.compile(r"(\s*)[-*+•]\s+(.*)")
NUMBERED = re.compile(r"(\s*)(\d{1,4})[.)]\s+(.*)")
QUOTE = re.compile(r"\s{0,3}>\s?(.*)")
TABLE_RULE = re.compile(r"\s*\|?\s*:?-{2,}:?\s*(?:\|\s*:?-{2,}:?\s*)*\|?\s*")
INLINE_ITEM = re.compile(r" - (?=[A-Z0-9]|\*\*)")       # an item of a list written on one line
TIMESTAMP = re.compile(r"\[?(?:(\d{1,2}):)?(\d{1,2}):(\d{2})\]?")
NESTED = 2                                     # spaces of indent that put a list line under the item above
GROUPS = ("Today", "Yesterday", "Previous 7 days", "Older")


# ---- answers ------------------------------------------------------------------------------------------
def _inline(text: str) -> str:
    """One line: escaped, then `code`, **bold** and *italics* (a backtick without its pair stays as typed)."""
    parts = text.split("`")
    paired = len(parts) - 1 if len(parts) % 2 == 0 else len(parts)      # an odd count leaves the last one open
    out = []
    for index, part in enumerate(parts):
        if index % 2 and index < paired:
            out.append(f"<code>{escape(part)}</code>")
            continue
        piece = LINK.sub(_link, str(escape(("`" if index % 2 else "") + part)))
        out.append(ITALIC.sub(r"<em>\1</em>", BOLD.sub(r"<strong>\1</strong>", piece)))
    return "".join(out)


def _link(match: re.Match) -> str:
    """[words](address), on escaped text: a link to a page of Dialo; for another site, its words and real domain as
    text; else just the words."""
    words, address = match.group(1), html.unescape(match.group(2))
    if address.startswith("/") and not address.startswith(("//", "/\\")):
        return f'<a href="{escape(address)}">{words}</a>'
    if WEB.fullmatch(address):
        return str(escape(words_and_domain(html.unescape(words), address)))
    return words


def _cells(row: str) -> list[str]:
    inner = row.strip()
    inner = inner[1:] if inner.startswith("|") else inner
    inner = inner[:-1] if inner.endswith("|") else inner
    return [cell.strip() for cell in inner.split("|")]


def _table(rows: list[str]) -> str:
    head = "".join(f"<th>{_inline(c)}</th>" for c in _cells(rows[0]))
    body = "".join("<tr>" + "".join(f"<td>{_inline(c)}</td>" for c in _cells(r)) + "</tr>" for r in rows[2:])
    return f'<div class="table-scroll"><table><thead><tr>{head}</tr></thead><tbody>{body}</tbody></table></div>'


def _list_item(line: str):
    """(indent, kind, start number, text) for a list line, else None."""
    if match := NUMBERED.fullmatch(line):
        return len(match.group(1)), "ol", int(match.group(2)), match.group(3)
    if (match := BULLET.fullmatch(line)) and not RULE.fullmatch(line):
        return len(match.group(1)), "ul", 1, match.group(2)
    return None


def _open(kind: str, start: int) -> str:
    return f'<ol start="{start}">' if kind == "ol" and start != 1 else f"<{kind}>"


class _Writer:
    """Builds the answer's HTML block by block; at most one list (with one nested level) is open at a time."""

    def __init__(self) -> None:
        self.out: list[str] = []
        self.para: list[str] = []
        self.items: list[dict] = []                # {"lines": [...], "sub": [(kind, start, text), ...]}
        self.kind, self.start = "", 1

    def paragraph(self, line: str) -> None:
        self.end_list()
        self.para.append(line.strip())

    def item(self, indent: int, kind: str, start: int, text: str) -> None:
        self.end_paragraph()
        if self.items and indent >= NESTED:
            self.items[-1]["sub"].append((kind, start, text))
            return
        if self.items and kind != self.kind:
            self.end_list()
        if not self.items:
            self.kind, self.start = kind, start
        self.items.append({"lines": [text], "sub": []})

    def continued(self, line: str) -> bool:
        """An indented line under a list item belongs to that item."""
        if self.items and line[:1].isspace() and line.strip():
            target = self.items[-1]
            if target["sub"]:
                kind, start, text = target["sub"][-1]
                target["sub"][-1] = (kind, start, f"{text}\n{line.strip()}")
            else:
                target["lines"].append(line.strip())
            return True
        return False

    def block(self, html: str) -> None:
        self.end()
        self.out.append(html)

    def end_paragraph(self) -> None:
        if self.para:
            self.out.append("<p>" + "<br>".join(_inline(p) for p in self.para) + "</p>")
            self.para = []

    def end_list(self) -> None:
        if not self.items:
            return
        html = [_open(self.kind, self.start)]
        for item in self.items:
            html.append("<li>" + "<br>".join(_inline(t) for t in item["lines"]) + self._sub(item["sub"]) + "</li>")
        self.out.append("".join(html) + f"</{self.kind}>")
        self.items = []

    @staticmethod
    def _sub(sub: list[tuple[str, int, str]]) -> str:
        html, kind = [], ""
        for item_kind, start, text in sub:
            if item_kind != kind:
                html.append((f"</{kind}>" if kind else "") + _open(item_kind, start))
                kind = item_kind
            html.append("<li>" + "<br>".join(_inline(t) for t in text.split("\n")) + "</li>")
        return "".join(html) + (f"</{kind}>" if kind else "")

    def end(self) -> None:
        self.end_paragraph()
        self.end_list()


def _unfold(line: str) -> list[str]:
    """A list Claude wrote on one line, as one line per item: 'Lead-in: - One - Two', '**Lead** - One - Two' or
    '- One - Two - Three'. Only " - " followed by a capital, a digit or ** counts, two or more of them, after a
    lead-in that ends with a colon or is all bold (or in a line that starts "- "); other dashes stay prose."""
    stripped = line.strip()
    if stripped.startswith(("#", ">", "|", "```")) or NUMBERED.fullmatch(line):
        return [line]
    indent = line[:len(line) - len(line.lstrip())]
    starts = stripped.startswith("- ")
    parts = INLINE_ITEM.split(stripped[2:] if starts else stripped)
    if len(parts) < 3:                                       # two separators at least
        return [line]
    if starts:
        return [f"{indent}- {part.strip()}" for part in parts]
    lead = parts[0].rstrip()
    if not (lead.endswith(":") or BOLD.fullmatch(lead)):
        return [line]
    return [indent + lead, *(f"{indent}- {part.strip()}" for part in parts[1:])]


def answer_html(text: str) -> Markup:
    """Dialo's answer as HTML: only tags written here, around text that is always escaped."""
    lines, fenced = [], False
    for line in (text or "").replace("\r\n", "\n").split("\n"):
        fenced = fenced != line.strip().startswith("```")
        lines.extend([line] if fenced or line.strip().startswith("```") else _unfold(line))
    page, index = _Writer(), 0
    while index < len(lines):
        line = lines[index]
        if line.strip().startswith("```"):
            code, index = [], index + 1
            while index < len(lines) and not lines[index].strip().startswith("```"):
                code.append(lines[index])
                index += 1
            page.block(f"<pre><code>{escape(chr(10).join(code))}</code></pre>")
        elif not line.strip():
            page.end()
        elif listed := _list_item(line):
            page.item(*listed)
        elif page.continued(line):
            pass
        elif match := HEADING.fullmatch(line):
            page.block(f"<h3>{_inline(match.group(1))}</h3>")
        elif RULE.fullmatch(line):
            page.block("<hr>")
        elif "|" in line and index + 1 < len(lines) and TABLE_RULE.fullmatch(lines[index + 1]):
            rows = [line, lines[index + 1]]
            index += 2
            while index < len(lines) and "|" in lines[index] and lines[index].strip():
                rows.append(lines[index])
                index += 1
            page.block(_table(rows))
            continue
        elif match := QUOTE.fullmatch(line):
            quoted = [match.group(1)]
            while index + 1 < len(lines) and (more := QUOTE.fullmatch(lines[index + 1])):
                quoted.append(more.group(1))
                index += 1
            page.block("<blockquote><p>" + "<br>".join(_inline(q) for q in quoted) + "</p></blockquote>")
        else:
            page.paragraph(line)
        index += 1
    page.end()
    return Markup("\n".join(page.out))


# ---- quotes and sources ------------------------------------------------------------------------------------
@dataclass(frozen=True)
class Source:
    quote: str
    label: str                  # the meeting's title (and the moment), or what else was quoted
    href: str | None            # the meeting, at the moment when the quote names one
    meeting: str = ""           # the meeting's name alone, when the quote comes from one


@dataclass(frozen=True)
class ShownMessage:
    id: int
    role: str
    content: str
    html: Markup | str          # the answer as HTML; "" for the person's own words, shown as typed
    sources: tuple[Source, ...] = ()


@dataclass(frozen=True)
class Cited:
    label: str
    href: str
    quotes: int


def seconds_at(where: str) -> int | None:
    """'[03:12]' or '[1:02:03]' as seconds into the meeting, else None."""
    match = TIMESTAMP.fullmatch((where or "").strip())
    if not match:
        return None
    hours, minutes, seconds = int(match.group(1) or 0), int(match.group(2)), int(match.group(3))
    return hours * 3600 + minutes * 60 + seconds if seconds < 60 else None


def _source(citation: dict, links: dict, titles: dict[int, str]) -> Source:
    where, quote = str(citation.get("where", "")), str(citation.get("quote", ""))
    meeting, moment = links.get(where), seconds_at(where)
    stamp = where.strip("[]") if moment is not None else ""
    title = titles.get(meeting) if meeting is not None else None
    if title:
        label = f"{title} · {stamp}" if stamp else title
    else:
        label = stamp or where.removeprefix("attachment: ")
    if meeting is None:
        return Source(quote=quote, label=label, href=None)
    return Source(quote=quote, label=label, href=f"/meetings/{meeting}" + (f"?t={moment}" if moment is not None else ""),
                  meeting=title or f"Meeting #{meeting}")


def shown_messages(messages: list[Message], titles: dict[int, str]) -> list[ShownMessage]:
    """Messages ready for the page: answers rendered, their quotes as sources with the meeting's title."""
    return [ShownMessage(id=m.id, role=m.role, content=m.content,
                         html=answer_html(m.content) if m.role == "assistant" else "",
                         sources=tuple(_source(c, m.links, titles) for c in m.citations) if m.role == "assistant" else ())
            for m in messages]


def cited_meetings(shown: list[ShownMessage]) -> list[Cited]:
    """Each meeting quoted in the conversation once, in the order it was first cited, with how many quotes."""
    found: dict[str, list] = {}
    for message in shown:
        for source in message.sources:
            if source.href:
                found.setdefault(source.href.split("?", 1)[0], [source.meeting, 0])[1] += 1
    return [Cited(label=label, href=href, quotes=count) for href, (label, count) in found.items()]


# ---- the chat list -----------------------------------------------------------------------------------------
def _group(chat: Chat, now: datetime) -> str:
    try:
        day = datetime.fromisoformat(chat.updated_at).astimezone(now.tzinfo).date()
    except (TypeError, ValueError):
        return GROUPS[-1]
    age = (now.date() - day).days
    return GROUPS[0] if age <= 0 else GROUPS[1] if age == 1 else GROUPS[2] if age < 7 else GROUPS[3]


def chat_groups(chats: list[Chat], now: datetime) -> list[tuple[str, list[Chat]]]:
    """The chats (newest first) under Today, Yesterday, Previous 7 days and Older; empty groups left out."""
    groups: dict[str, list[Chat]] = {label: [] for label in GROUPS}
    for chat in chats:
        groups[_group(chat, now)].append(chat)
    return [(label, items) for label, items in groups.items() if items]


def matching(chats: list[Chat], find: str) -> list[Chat]:
    """The chats whose title holds the search words, in any case."""
    wanted = " ".join((find or "").lower().split())
    return [c for c in chats if wanted in c.title.lower()] if wanted else list(chats)
