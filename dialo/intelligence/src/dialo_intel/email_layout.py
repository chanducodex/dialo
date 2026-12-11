"""The look of Dialo's emails: one table-based layout with inline styles (what email clients render),
and the matching plain-text version. Every piece of meeting text is escaped here."""
from __future__ import annotations

from dataclasses import dataclass, field
from html import escape

MAROON, INK, GREY, LINE, SOFT, BAND = "#821719", "#231F20", "#6D6E71", "#E7E4DE", "#F8ECEC", "#F3E3E3"
FONT = "font-family:Segoe UI,Helvetica,Arial,sans-serif;"

# What Claude's recommended-action types say in plain words (the one mapping every screen and email uses)
ACTION_WORDS = {"SET_UP_MEETING": "Set up a meeting", "SEND_EMAIL": "Send an email", "SHARE_DOCUMENT": "Share a document",
                "SEND_PROPOSAL": "Send a proposal", "FOLLOW_UP_CALL": "Follow-up call", "UPDATE_CRM": "Update the CRM",
                "MISCELLANEOUS": "Other"}


def action_label(token: str | None) -> str:
    """'SHARE_DOCUMENT' -> 'Share a document'. An unknown token is made readable instead of shown raw."""
    key = str(token or "").strip().upper().replace(" ", "_").replace("-", "_")
    if key in ACTION_WORDS:
        return ACTION_WORDS[key]
    words = key.replace("_", " ").strip().lower()
    return words.capitalize() if words else ACTION_WORDS["MISCELLANEOUS"]


@dataclass(frozen=True)
class Section:
    title: str
    paragraphs: list[str] = field(default_factory=list)
    items: list[str] = field(default_factory=list)
    pairs: list[tuple[str, str]] = field(default_factory=list)
    table: tuple[tuple[str, ...], list[tuple[str, ...]]] | None = None
    chips: list[tuple[str, str]] = field(default_factory=list)      # (text, small label after it)
    hide_empty: bool = False

    @property
    def empty(self) -> bool:
        return not (self.paragraphs or self.items or self.pairs or self.chips or (self.table and self.table[1]))


@dataclass(frozen=True)
class Frame:
    """What surrounds the sections: the band, the line under the title, buttons and the footer."""
    band: str = ""
    meta: tuple[tuple[str, str], ...] = ()               # (text, link or "")
    highlight: str = ""
    callout: str = ""                                    # one large line to read at a glance, such as a sign-in code
    buttons: tuple[tuple[str, str], ...] = ()
    footer: tuple[tuple[str, str], ...] = ()             # (text, link or "")


def _cell(text: str, head: bool = False) -> str:
    tag, weight = ("th", "font-weight:600;") if head else ("td", "")
    return (f"<{tag} style=\"{FONT}{weight}text-align:left;padding:6px 8px;border-bottom:1px solid {LINE};"
            f"font-size:13px;color:{INK}\">{escape(text)}</{tag}>")


def _link(text: str, href: str, colour: str = MAROON) -> str:
    if not href:
        return escape(text)
    return f"<a href=\"{escape(href)}\" style=\"color:{colour};font-weight:600;text-decoration:none\">{escape(text)}</a>"


def _chip(label: str) -> str:
    label = action_label(label)
    return (f" <span style=\"{FONT}display:inline-block;font-size:10px;font-weight:700;letter-spacing:.4px;"
            f"color:{MAROON};background:{SOFT};border:1px solid {LINE};border-radius:999px;padding:1px 8px;"
            f"vertical-align:middle\">{escape(label)}</span>")


def _section_html(s: Section) -> str:
    if s.empty and s.hide_empty:
        return ""
    parts = [f"<h2 style=\"{FONT}font-size:15px;color:{MAROON};margin:22px 0 8px\">{escape(s.title)}</h2>"]
    if s.empty:
        parts.append(f"<p style=\"{FONT}font-size:13px;color:{GREY};margin:0\">Nothing this time.</p>")
    parts += [f"<p style=\"{FONT}font-size:14px;color:{INK};line-height:1.5;margin:0 0 10px\">{escape(p)}</p>"
              for p in s.paragraphs]
    bullets = [escape(i) for i in s.items] + [escape(text) + _chip(label) for text, label in s.chips]
    if bullets:
        lis = "".join(f"<li style=\"margin:0 0 6px\">{b}</li>" for b in bullets)
        parts.append(f"<ul style=\"{FONT}font-size:14px;color:{INK};line-height:1.45;padding-left:20px;margin:0\">"
                     f"{lis}</ul>")
    if s.pairs:
        cells = "".join(f"<td style=\"{FONT}padding:8px 14px 8px 0\"><div style=\"font-size:12px;color:{GREY}\">"
                        f"{escape(k)}</div><div style=\"font-size:18px;font-weight:700;color:{INK}\">{escape(v)}</div></td>"
                        for k, v in s.pairs)
        parts.append(f"<table role=\"presentation\" cellpadding=\"0\" cellspacing=\"0\"><tr>{cells}</tr></table>")
    if s.table and s.table[1]:
        head = "".join(_cell(h, True) for h in s.table[0])
        rows = "".join("<tr>" + "".join(_cell(c) for c in row) + "</tr>" for row in s.table[1])
        parts.append(f"<table role=\"presentation\" cellpadding=\"0\" cellspacing=\"0\" width=\"100%\" "
                     f"style=\"border-collapse:collapse\"><tr>{head}</tr>{rows}</table>")
    return "".join(parts)


def _buttons(buttons) -> str:
    if not buttons:
        return ""
    links = "".join(f"<a href=\"{escape(href)}\" style=\"{FONT}display:inline-block;background:{MAROON};color:#ffffff;"
                    f"text-decoration:none;font-weight:600;font-size:15px;padding:12px 22px;border-radius:8px;"
                    f"margin:0 10px 10px 0\">{escape(label)}</a>" for label, href in buttons)
    return f"<p style=\"margin:26px 0 0\">{links}</p>"


def layout(heading: str, intro: str, sections: list[Section], logo_url: str = "",
           button: tuple[str, str] | None = None, frame: Frame | None = None) -> str:
    """The email body (a fragment; the mailer sends it as the HTML body)."""
    frame = frame or Frame(buttons=(button,) if button else ())
    brand = (f"<img src=\"{escape(logo_url)}\" alt=\"Dialo\" height=\"28\" style=\"display:block;border:0\">"
             if logo_url else f"<span style=\"{FONT}font-size:18px;font-weight:800;letter-spacing:2px;"
                              f"color:{MAROON}\">DIALO</span>")
    band = (f"<div style=\"{FONT}background:{BAND};color:{MAROON};font-weight:700;font-size:14px;border-radius:8px;"
            f"padding:10px 14px;margin:16px 0 0\">{escape(frame.band)}</div>") if frame.band else ""
    meta = " · ".join(_link(text, href) for text, href in frame.meta)
    meta_html = f"<p style=\"{FONT}font-size:13px;color:{GREY};margin:6px 0 0\">{meta}</p>" if meta else ""
    highlight = (f"<p style=\"{FONT}font-size:14px;color:{INK};margin:10px 0 0\"><strong>{escape(frame.highlight)}"
                 f"</strong></p>") if frame.highlight else ""
    callout_html = (f"<div style=\"font-family:Consolas,Menlo,'Courier New',monospace;font-size:34px;font-weight:700;"
                    f"letter-spacing:8px;color:{MAROON};background:{SOFT};border:1px solid {LINE};border-radius:10px;"
                    f"padding:16px 12px;margin:20px 0 4px;text-align:center\">{escape(frame.callout)}</div>"
                    ) if frame.callout else ""
    intro_html = f"<p style=\"{FONT}font-size:13px;color:{GREY};margin:0\">{escape(intro)}</p>" if intro else ""
    footer = " · ".join(_link(text, href, GREY) for text, href in frame.footer)
    return (f"<div style=\"background:{SOFT};padding:24px 12px\"><table role=\"presentation\" cellpadding=\"0\" "
            f"cellspacing=\"0\" width=\"100%\" style=\"max-width:640px;margin:0 auto;background:#ffffff;"
            f"border-radius:12px;border:1px solid {LINE}\"><tr><td style=\"padding:24px 28px\">{brand}{band}"
            f"<h1 style=\"{FONT}font-size:20px;color:{INK};margin:18px 0 4px\">{escape(heading)}</h1>"
            f"{intro_html}{meta_html}{highlight}{callout_html}" + "".join(_section_html(s) for s in sections) + _buttons(frame.buttons) +
            f"<p style=\"{FONT}font-size:11px;color:{GREY};margin:28px 0 0\">Sent by Dialo by Atlas Systems. "
            f"{footer or 'Change what you receive under Emails in Dialo.'}</p></td></tr></table></div>")


def plain(heading: str, intro: str, sections: list[Section], button: tuple[str, str] | None = None,
          frame: Frame | None = None) -> str:
    frame = frame or Frame(buttons=(button,) if button else ())
    out = [line for line in (frame.band, heading, intro,
                             " · ".join(f"{t} ({h})" if h else t for t, h in frame.meta), frame.highlight, frame.callout) if line]
    out.append("")
    for s in sections:
        if s.empty and s.hide_empty:
            continue
        out += [s.title, "-" * len(s.title)]
        out += s.paragraphs + [f"- {i}" for i in s.items] + [f"- {t} [{action_label(c)}]" for t, c in s.chips]
        out += [f"{k}: {v}" for k, v in s.pairs]
        if s.table and s.table[1]:
            out += [" | ".join(row) for row in s.table[1]]
        if s.empty:
            out.append("Nothing this time.")
        out.append("")
    out += [f"{label}: {href}" for label, href in frame.buttons]
    out += [f"{t}: {h}" if h else t for t, h in frame.footer]
    return "\n".join(out)
