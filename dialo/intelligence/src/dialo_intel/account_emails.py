"""The emails about signing in: the one-time code, the invitation and the password reset.

All three share one premium layout (email_premium): maroon header band with the white Voice D mark and the Dialo
wordmark, a card with a serif headline, a primary button or the code in a large tile, an ignore-it line, and a
footer for "Dialo by Atlas Systems", with a plain-text version. None of them ever contains a password: only a
one-time code or a one-time set-password link. Nothing here sends anything.

The logo is DIALO_EMAIL_LOGO_URL when set (an https image that looks right on maroon, so a white mark), else the
white mark Dialo serves itself at /static/email/ when Dialo's address is https, else just the word "Dialo".
"""
from __future__ import annotations

import base64
from pathlib import Path

from dialo_intel.email_premium import Copy, render_html, render_text
from dialo_intel.login_codes import CODE_TTL
from dialo_intel.notify import Email

MINUTES = int(CODE_TTL.total_seconds() // 60)
LINK_HOURS = 24
KINDS = ("otp", "invite", "reset")
ADMIN_ADDED = "A Dialo admin set up your account."
RESET_ASKED = "A Dialo admin made a new set-password link for your account. Your earlier links no longer work."
SAMPLE_CODE, SAMPLE_LINK_TOKEN = "482913", "SAMPLE-LINK-NOT-REAL"
MARK_PATH = "/static/email/dialo-mark-white.png"
MARK_FILE = Path(__file__).parent / "static" / "email" / "dialo-mark-white.png"


def logo_for(base_url: str, logo_url: str = "") -> str:
    """The https image for the header: the configured one, else Dialo's own white mark, else none."""
    if logo_url.startswith("https://"):
        return logo_url
    base = base_url.rstrip("/")
    return f"{base}{MARK_PATH}" if base.startswith("https://") else ""


def _email(kind: str, copy: Copy, subject: str, logo: str) -> Email:
    return Email(kind, f"{kind}:{copy.address}", (copy.address,), subject, render_html(copy, logo), render_text(copy))


def code_email(address: str, code: str, base_url: str, logo_url: str = "") -> Email:
    """The one-time sign-in code: large and easy to copy, with its life span and an ignore-it line."""
    copy = Copy(
        address=address, eyebrow="One-time code", headline="Your Dialo sign-in code",
        paragraphs=("Enter this code in the browser where you asked for it. It works once.",),
        code=" ".join((code[:3], code[3:])), code_note=f"Expires in {MINUTES} minutes",
        button=("Open the sign-in page", f"{base_url.rstrip('/')}/login/code"),
        why=("You got this because someone asked to sign in to Dialo with this email address. If it wasn't you, "
             "ignore this email: nobody can sign in without the code, and nothing about your account has changed."),
        preheader=f"Your code is {code[:3]} {code[3:]}. It expires in {MINUTES} minutes.")
    return _email("otp", copy, f"{code} is your Dialo sign-in code", logo_for(base_url, logo_url))


def link_email(address: str, url: str, logo_url: str = "", reason: str = "", reset: bool = False,
               base_url: str = "") -> Email:
    """A one-time set-password link: an invitation, or (reset) a new link for someone who has an account."""
    reason = reason or (RESET_ASKED if reset else ADMIN_ADDED)
    heading = "Reset your Dialo password" if reset else "Set your Dialo password"
    copy = Copy(
        address=address, eyebrow="Password reset" if reset else "Welcome to Dialo",
        headline="Choose a new password" if reset else "Set your password to get started",
        paragraphs=(reason, f"Choose your password and you're in. The link works once, for {LINK_HOURS} hours."),
        button=("Set my password", url), fallback="Open the link in your browser",
        why=("You got this because a Dialo admin added or reset this email address. If you weren't expecting it, "
             "ignore this email: without the link nobody can choose a password for your account."),
        preheader=f"{heading}. The link works once, for {LINK_HOURS} hours.")
    return _email("reset" if reset else "invite", copy, heading, logo_for(base_url, logo_url))


def sample_email(kind: str, address: str, base_url: str, logo_url: str = "") -> Email:
    """One of the designed emails with a made-up code or link, to see (or be sent) what people get."""
    if kind == "otp":
        return code_email(address, SAMPLE_CODE, base_url, logo_url)
    link = f"{base_url.rstrip('/')}/set-password?token={SAMPLE_LINK_TOKEN}"
    if kind == "invite":
        return link_email(address, link, logo_url, ADMIN_ADDED, base_url=base_url)
    if kind == "reset":
        return link_email(address, link, logo_url, RESET_ASKED, reset=True, base_url=base_url)
    raise ValueError(f"kind must be one of {', '.join(KINDS)}")


def preview_page(email: Email, embed_logo_for: str = "") -> str:
    """The email's HTML as a self-contained page for a browser. `embed_logo_for` is the https logo address in the
    email: it is swapped for the mark itself, so the saved file shows the logo with no network."""
    html = email.html
    if embed_logo_for and MARK_FILE.exists():
        data = base64.b64encode(MARK_FILE.read_bytes()).decode("ascii")
        html = html.replace(embed_logo_for, f"data:image/png;base64,{data}")
    return html
