"""The designed sign-in emails (code, invitation, reset) and the command that renders or sends samples."""
import re

import pytest

from dialo_intel import cli, cli_mail
from pathlib import Path

from dialo_intel import account_emails
from dialo_intel.account_emails import (KINDS, SAMPLE_CODE, code_email, link_email, logo_for, preview_page,
                                        sample_email)
from dialo_intel.mailer import MailConfig, MailError

BASE, LOGO = "https://dialo.example.test", "https://dialo.example.test/logo.png"


def visible(html: str) -> str:
    """What a person reads: the HTML without its tags and style block."""
    return re.sub(r"<[^>]+>", " ", re.sub(r"<style>.*?</style>", "", html, flags=re.S))


def test_the_code_email_is_premium_with_a_large_code_tile_and_a_plain_text_alternative():
    email = code_email("sam@example.test", "042911", BASE, LOGO)
    html = email.html
    assert email.kind == "otp" and email.to == ("sam@example.test",) and email.subject == "042911 is your Dialo sign-in code"
    assert html.startswith("<!doctype html>") and 'name="color-scheme"' in html and "max-width:600px" in html
    assert "background:#821719" in html and f'<img src="{LOGO}" alt="Dialo"' in html and ">Dialo</span>" in html
    assert "Georgia" in html and "border-radius:999px" in html and "font-size:40px" in html
    assert ">042 911</span>" in html and "Expires in 10 minutes" in html and "ignore this email" in html
    assert f'href="{BASE}/login/code"' in html and "Dialo by Atlas Systems" in html
    assert "042 911" in email.text and "Expires in 10 minutes" in email.text and "ignore this email" in email.text
    assert "<" not in email.text and "Dialo by Atlas Systems" in email.text


def test_the_logo_is_the_configured_one_then_dialos_own_white_mark_then_just_the_word():
    assert logo_for("https://dialo.example.test/", "") == "https://dialo.example.test/static/email/dialo-mark-white.png"
    assert logo_for("https://dialo.example.test", "https://cdn.example.test/white.png") == "https://cdn.example.test/white.png"
    assert logo_for("https://dialo.example.test", "http://cdn.example.test/white.png").startswith("https://dialo.example")
    assert logo_for("http://dialo.localhost:3220", "") == ""
    plain_header = code_email("sam@example.test", "042911", "http://dialo.localhost:3220").html
    assert "<img" not in plain_header and ">Dialo</span>" in plain_header
    assert (Path(account_emails.MARK_FILE)).exists()


def test_invitations_and_resets_share_the_layout_but_say_different_things():
    url = f"{BASE}/set-password?token=SAMPLE&x=1"
    invite = link_email("sam@example.test", url, LOGO)
    reset = link_email("sam@example.test", url, LOGO, reset=True)
    assert (invite.kind, reset.kind) == ("invite", "reset")
    assert invite.subject == "Set your Dialo password" and reset.subject == "Reset your Dialo password"
    assert "A Dialo admin set up your account." in invite.text and "new set-password link" in reset.text
    for email in (invite, reset):
        assert 'href="https://dialo.example.test/set-password?token=SAMPLE&amp;x=1"' in email.html
        assert "Set my password" in email.html and "Button not working?" in email.html
        assert "24 hours" in email.text and f'<img src="{LOGO}"' in email.html and "border-radius:999px" in email.html
        assert f"Set my password: {url}" in email.text                         # the plain text needs the address itself
    assert invite.html.count("<table") == reset.html.count("<table")


def test_no_long_address_is_shown_as_text_and_no_password_is_ever_in_an_email():
    url = f"{BASE}/set-password?token=SAMPLE-LONG-TOKEN-VALUE"
    for email in (link_email("sam@example.test", url, LOGO), code_email("sam@example.test", "042911", BASE, LOGO)):
        assert "SAMPLE-LONG-TOKEN" not in visible(email.html) and "/login/code" not in visible(email.html)
    for kind in KINDS:
        sample = sample_email(kind, "you@example.test", BASE, LOGO)
        assert "plum-orbit" not in sample.html + sample.text and "temporary password" not in (sample.html + sample.text).lower()


def test_text_in_the_emails_is_escaped():
    email = link_email("sam@example.test", BASE + "/x", reason="<script>alert(1)</script>")
    assert "<script>" not in email.html and "&lt;script&gt;" in email.html
    assert "<b>" not in code_email("<b>x@example.test", "042911", BASE).html


@pytest.mark.parametrize("kind", KINDS)
def test_every_kind_has_a_sample_with_a_made_up_code_or_link(kind):
    email = sample_email(kind, "you@example.test", BASE, LOGO)
    assert email.kind == kind and email.to == ("you@example.test",)
    assert (SAMPLE_CODE in email.subject) if kind == "otp" else ("SAMPLE-LINK-NOT-REAL" in email.text)
    page = preview_page(email)
    assert page.startswith("<!doctype html>") and "<title>" in page and LOGO not in preview_page(email, LOGO)
    assert "data:image/png;base64," in preview_page(email, LOGO)


def test_an_unknown_kind_is_refused():
    with pytest.raises(ValueError, match="kind must be"):
        sample_email("promo", "you@example.test", BASE)


# ---- the command ------------------------------------------------------------------------------------------
def test_the_command_saves_html_previews_without_any_credentials(tmp_path, monkeypatch, capsys):
    for name in ("DIALO_MAIL_TRANSPORT", "DIALO_GMAIL_TOKEN_FILE", "DIALO_GMAIL_TOKEN_JSON", "DIALO_GRAPH_ENV_FILE"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(cli_mail, "load_mail_config", lambda: (_ for _ in ()).throw(AssertionError("read credentials")))
    assert cli.main(["send-test-email", "--kind", "all", "--save", str(tmp_path / "previews")]) == 0
    assert sorted(p.name for p in (tmp_path / "previews").iterdir()) == ["invite.html", "otp.html", "reset.html"]
    assert SAMPLE_CODE[:3] in (tmp_path / "previews" / "otp.html").read_text(encoding="utf-8")


class Recorder:
    def __init__(self, fail=False):
        self.sent, self.fail = [], fail

    def send(self, email, to):
        if self.fail:
            raise MailError("Gmail refused the email (403: PERMISSION_DENIED).")
        self.sent.append((email, list(to)))


def configured(monkeypatch, mailer):
    config = MailConfig(transport="gmail")
    monkeypatch.setattr(cli_mail, "load_mail_config", lambda: type("C", (), {"configured": True, "provider": "Gmail",
                                                                              "logo_url": LOGO})())
    monkeypatch.setattr(cli_mail, "make_mailer", lambda _config: mailer)
    return config


def test_the_command_sends_the_chosen_sample_through_the_transport(monkeypatch, capsys):
    mailer = Recorder()
    configured(monkeypatch, mailer)
    assert cli.main(["send-test-email", "--to", "you@example.test", "--kind", "otp"]) == 0
    (email, to), = mailer.sent
    assert to == ["you@example.test"] and email.subject.startswith("[Sample] ") and SAMPLE_CODE in email.subject
    assert "sent to you@example.test through Gmail" in capsys.readouterr().out
    assert cli.main(["send-test-email", "--to", "you@example.test", "--kind", "all"]) == 0
    assert len(mailer.sent) == 4


def test_the_command_reports_failures_and_missing_setup(monkeypatch, capsys):
    configured(monkeypatch, Recorder(fail=True))
    assert cli.main(["send-test-email", "--to", "you@example.test", "--kind", "reset"]) == 1
    assert "not sent" in capsys.readouterr().err
    monkeypatch.setattr(cli_mail, "load_mail_config", lambda: MailConfig(transport="gmail"))
    assert cli.main(["send-test-email", "--to", "you@example.test", "--kind", "otp"]) == 1
    assert "Mail isn't set up" in capsys.readouterr().err
    assert cli.main(["send-test-email", "--to", "not an address", "--kind", "otp"]) == 1
    assert cli.main(["send-test-email", "--kind", "otp"]) == 1
