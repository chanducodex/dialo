"""The look of Dialo's account emails (sign-in code, invitation, password reset): a maroon header band with the white
Voice D mark and the Dialo wordmark, a soft off-white card, a serif headline, short copy, one big rounded button, the
one-time code in a large spaced monospace tile, a quiet footer, and a plain-text version of the same words.

Email-safe on purpose: tables, inline CSS, a 600px card, system fonts, no scripts, no external fonts. The logo is a hosted
https image with alt text; the word "Dialo" beside it is live text, so the header reads without the image. A `<style>`
block adds dark mode (`color-scheme`) and the narrow-screen layout where clients support it; every colour is also
inline, so clients that drop the block still show a complete, readable email. All text is escaped here.
"""
from __future__ import annotations

from dataclasses import dataclass
from html import escape

MAROON, MAROON_DARK, INK, GREY = "#821719", "#6B1214", "#231F20", "#6D6E71"
PAGE, PAPER, LINE, TILE_LINE = "#F1ECE6", "#FBF9F6", "#E7E0D8", "#E3D3D1"
SANS = "-apple-system,'Segoe UI',Roboto,Helvetica,Arial,sans-serif"
SERIF = "Georgia,'Sitka Heading','Times New Roman',serif"
MONO = "'SF Mono',Consolas,Menlo,'Courier New',monospace"
COMPANY = "Dialo by Atlas Systems"

STYLE = f"""
@media (prefers-color-scheme: dark) {{
  body, .page {{ background:#141011 !important; }}
  .card {{ background:#1E191A !important; border-color:#3A3031 !important; }}
  .ink {{ color:#F4EEEC !important; }} .muted {{ color:#B9AFAD !important; }}
  .tile {{ background:#2A2223 !important; border-color:#4A3B3C !important; }} .code {{ color:#FFB3B5 !important; }}
  .btn, .btn a {{ background:#C8383C !important; }} .rule {{ border-color:#3A3031 !important; }}
  .band {{ background:{MAROON_DARK} !important; }} .eyebrow, .link {{ color:#FF9EA1 !important; }}
}}
@media (max-width: 480px) {{
  .px {{ padding-left:22px !important; padding-right:22px !important; }}
  .code {{ font-size:32px !important; letter-spacing:6px !important; }}
  .btn, .btn a {{ display:block !important; }} .hide-sm {{ display:none !important; }}
  h1.headline {{ font-size:26px !important; }}
}}"""


@dataclass(frozen=True)
class Copy:
    """Everything one account email says."""
    address: str
    eyebrow: str
    headline: str
    paragraphs: tuple[str, ...]
    why: str
    code: str = ""                                 # shown large when given, such as "482 913"
    code_note: str = ""
    button: tuple[str, str] | None = None          # (label, url)
    fallback: str = ""                             # the visible words of the link shown if the button doesn't work
    preheader: str = ""


def _logo(logo_url: str) -> str:
    if not logo_url:
        return ""
    return (f"<td width=\"56\" valign=\"middle\" style=\"width:56px\"><img src=\"{escape(logo_url, quote=True)}\" "
            f"alt=\"Dialo\" width=\"44\" height=\"44\" style=\"display:block;border:0;outline:none;width:44px;height:44px\">"
            f"</td>")


def _band(logo_url: str) -> str:
    return (f"<tr><td class=\"band px\" bgcolor=\"{MAROON}\" style=\"background:{MAROON};padding:24px 36px\">"
            f"<table role=\"presentation\" width=\"100%\" cellpadding=\"0\" cellspacing=\"0\"><tr>{_logo(logo_url)}"
            f"<td valign=\"middle\"><span style=\"font-family:{SERIF};font-size:26px;font-weight:700;letter-spacing:1px;"
            f"color:#FFFFFF\">Dialo</span></td>"
            f"<td class=\"hide-sm\" align=\"right\" valign=\"middle\"><span style=\"font-family:{SANS};font-size:12px;"
            f"letter-spacing:1.5px;text-transform:uppercase;color:#F1D4D4\">by Atlas Systems</span></td></tr></table></td></tr>")


def _code_tile(code: str, note: str) -> str:
    return (f"<table role=\"presentation\" width=\"100%\" cellpadding=\"0\" cellspacing=\"0\" style=\"margin:30px 0 8px\"><tr>"
            f"<td class=\"tile\" align=\"center\" bgcolor=\"#FFFFFF\" style=\"background:#FFFFFF;border:1px solid {TILE_LINE};"
            f"border-radius:14px;padding:24px 8px\"><span class=\"code\" style=\"font-family:{MONO};font-size:40px;"
            f"line-height:1.1;font-weight:700;letter-spacing:10px;padding-left:10px;color:{MAROON};white-space:nowrap;"
            f"-webkit-user-select:all;user-select:all\">{escape(code)}</span></td></tr></table>"
            + (f"<p class=\"muted\" style=\"margin:0 0 4px;text-align:center;font-family:{SANS};font-size:13px;"
               f"color:{GREY}\">{escape(note)}</p>" if note else ""))


def _button(label: str, url: str) -> str:
    return (f"<table role=\"presentation\" cellpadding=\"0\" cellspacing=\"0\" style=\"margin:30px 0 8px\"><tr>"
            f"<td class=\"btn\" align=\"center\" bgcolor=\"{MAROON}\" style=\"background:{MAROON};border-radius:999px\">"
            f"<a href=\"{escape(url, quote=True)}\" style=\"display:inline-block;padding:16px 40px;font-family:{SANS};"
            f"font-size:16px;font-weight:700;color:#FFFFFF;text-decoration:none;border-radius:999px;background:{MAROON}\">"
            f"{escape(label)}</a></td></tr></table>")


def render_html(copy: Copy, logo_url: str = "") -> str:
    paragraphs = "".join(f"<p class=\"ink\" style=\"margin:0 0 14px;font-family:{SANS};font-size:16px;line-height:1.6;"
                         f"color:#4A4546\">{escape(p)}</p>" for p in copy.paragraphs)
    fallback = ""
    if copy.button and copy.fallback:
        fallback = (f"<p class=\"muted\" style=\"margin:10px 0 0;font-family:{SANS};font-size:13px;color:{GREY}\">"
                    f"Button not working? <a class=\"link\" href=\"{escape(copy.button[1], quote=True)}\" style=\"color:{MAROON};"
                    f"font-weight:600\">{escape(copy.fallback)}</a></p>")
    hidden = (f"<div style=\"display:none;max-height:0;overflow:hidden;opacity:0;color:transparent\">"
              f"{escape(copy.preheader or copy.headline)}</div>")
    return (
        f"<!doctype html>\n<html lang=\"en\"><head><meta charset=\"utf-8\">"
        f"<meta name=\"viewport\" content=\"width=device-width,initial-scale=1\">"
        f"<meta name=\"color-scheme\" content=\"light dark\"><meta name=\"supported-color-schemes\" content=\"light dark\">"
        f"<title>{escape(copy.headline)}</title><style>{STYLE}</style></head>"
        f"<body style=\"margin:0;padding:0;background:{PAGE}\">{hidden}"
        f"<table role=\"presentation\" class=\"page\" width=\"100%\" cellpadding=\"0\" cellspacing=\"0\" bgcolor=\"{PAGE}\" "
        f"style=\"background:{PAGE}\"><tr><td align=\"center\" style=\"padding:32px 12px\">"
        f"<table role=\"presentation\" class=\"card\" width=\"600\" cellpadding=\"0\" cellspacing=\"0\" "
        f"style=\"width:100%;max-width:600px;background:{PAPER};border:1px solid {LINE};border-radius:16px;"
        f"border-collapse:separate;overflow:hidden\">{_band(logo_url)}"
        f"<tr><td class=\"px\" style=\"padding:40px 36px 30px\">"
        f"<p class=\"eyebrow\" style=\"margin:0 0 12px;font-family:{SANS};font-size:12px;font-weight:700;letter-spacing:2px;"
        f"text-transform:uppercase;color:{MAROON}\">{escape(copy.eyebrow)}</p>"
        f"<h1 class=\"headline ink\" style=\"margin:0 0 16px;font-family:{SERIF};font-size:32px;line-height:1.2;"
        f"font-weight:700;color:{INK}\">{escape(copy.headline)}</h1>{paragraphs}"
        + (_code_tile(copy.code, copy.code_note) if copy.code else "")
        + (_button(*copy.button) if copy.button else "") + fallback
        + f"</td></tr><tr><td class=\"px\" style=\"padding:0 36px\"><div class=\"rule\" style=\"border-top:1px solid {LINE};"
          f"font-size:0;line-height:0;height:0\">&nbsp;</div></td></tr>"
          f"<tr><td class=\"px\" style=\"padding:20px 36px 32px\"><p class=\"muted\" style=\"margin:0 0 14px;"
          f"font-family:{SANS};font-size:13px;line-height:1.6;color:{GREY}\">{escape(copy.why)}</p>"
          f"<p class=\"muted\" style=\"margin:0;font-family:{SANS};font-size:12px;color:{GREY}\">"
          f"<strong>{COMPANY}</strong> &middot; Sent to {escape(copy.address)}</p></td></tr></table></td></tr></table>"
          f"</body></html>\n")


def render_text(copy: Copy) -> str:
    lines = [COMPANY, "", copy.eyebrow.upper(), copy.headline, "", *copy.paragraphs, ""]
    if copy.code:
        lines += [f"Your code: {copy.code}", copy.code_note, ""] if copy.code_note else [f"Your code: {copy.code}", ""]
    if copy.button:
        lines += [f"{copy.button[0]}: {copy.button[1]}", ""]
    lines += [copy.why, "", f"{COMPANY} - sent to {copy.address}"]
    return "\n".join(lines)
