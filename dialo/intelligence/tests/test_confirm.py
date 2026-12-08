"""One confirm dialog for every destructive action (static/confirm.js, loaded once from templates/base.html), and result
banners that show once (static/ui.js). The forms keep posting without script, so the markup is what is tested here;
the dialog itself is checked in a browser."""
import re
import shutil
import subprocess

import pytest

from dialo_intel.web_common import HERE

TEMPLATES = HERE / "templates"
STATIC = HERE / "static"
FORM_OR_TAG = re.compile(r"<(form|button|a)\b[^>]*>", re.S)


def text_of(name: str) -> str:
    return (TEMPLATES / name).read_text(encoding="utf-8")


def asking(name: str, anchor: str) -> str:
    """The markup that must carry data-confirm: a form (its tag and what is inside it) or a single button/link."""
    text = text_of(name)
    at = text.index(anchor)                                   # fails loudly when the control moved or vanished
    start = text.rfind("<", 0, at)
    open_tag = FORM_OR_TAG.match(text, start)
    assert open_tag, f"{anchor!r} in {name} is not inside a tag"
    if open_tag.group(1) != "form":
        return open_tag.group(0)
    return text[start:text.index("</form>", at)]


# Every destructive POST that has to ask first: (template, text that identifies the form or the button)
DESTRUCTIVE = [
    ("_comments.html", 'action="/meetings/{{ ref.meeting_id }}/comments/{{ c.id }}/delete"'),
    ("chat.html", 'action="/chat/{{ c.id }}/delete"'),
    ("fields.html", 'action="/settings/fields/{{ editing.id }}/delete"'),
    ("live.html", 'action="/admin/live/stop"'),
    ("profile.html", 'action="/profile/webhook/rotate"'),
    ("profile.html", 'action="/profile/keys/{{ k.id }}/revoke"'),
    ("routines.html", 'action="/routines/{{ chosen.id }}/delete"'),
    ("share_manage.html", 'action="/meetings/{{ ref.meeting_id }}/share/grant/{{ g.user_id }}/revoke"'),
    ("share_manage.html", 'action="/meetings/{{ ref.meeting_id }}/share/link/{{ l.id }}/revoke"'),
    ("users.html", 'action="/admin/users/{{ u.id }}/active"'),
    ("workspace_about.html", 'action="/workspace/members/remove"'),
    ("workspace_about.html", 'action="/workspace/invites/revoke"'),
    ("workspace_manage.html", 'action="/workspace/unshare"'),
    ("workspace_manage.html", 'action="/workspace/leave"'),
    ("plan_meeting.html", 'action="/meetings/{{ plan.id }}/plan/cancel"'),
    ("emails.html", 'name="action" value="clear"'),
]


@pytest.mark.parametrize(("template", "anchor"), DESTRUCTIVE, ids=[f"{t}:{a[:48]}" for t, a in DESTRUCTIVE])
def test_a_destructive_control_asks_first_and_says_what_it_affects(template, anchor):
    markup = asking(template, anchor)
    body = re.search(r'data-confirm="([^"]+)"', markup)
    title = re.search(r'data-confirm-title="([^"]+)"', markup)
    action = re.search(r'data-confirm-action="([^"]+)"', markup)
    assert body and len(body.group(1)) > 25, "data-confirm needs a sentence: what is affected and what happens next"
    assert title and action, "a title and a button word of its own, not the default"


# Destructive-looking forms that are deliberately without data-confirm, and why
OWNED_ELSEWHERE = {"skills.html", "workspace.html", "meeting.html", "index.html"}   # their own dialog, or another owner edits them
ALREADY_GUARDED = {("calendar.html", "/disconnect"): "behind a required tick box the server also checks",
                   ("workspace_manage.html", "/workspace/delete"): "behind typing the workspace id"}
RISKY = re.compile(r'action="[^"]*(?:/delete|/revoke|/rotate|/remove|/unshare|/leave|/disconnect|/cancel|/stop)[^"]*"')


def test_no_other_destructive_form_slips_through():
    unasked = []
    for path in sorted(TEMPLATES.glob("*.html")):
        if path.name in OWNED_ELSEWHERE:
            continue
        for form in re.finditer(r"<form[^>]*>.*?</form>", path.read_text(encoding="utf-8"), re.S):
            tag = form.group(0).split(">", 1)[0]
            found = RISKY.search(tag)
            if not found or "data-confirm" in form.group(0):
                continue
            if any(path.name == name and part in tag for (name, part) in ALREADY_GUARDED):
                continue
            unasked.append(f"{path.name}: {found.group(0)}")
    assert unasked == []


# ---- the script ----------------------------------------------------------------------------------------------------
def test_confirm_js_is_loaded_once_by_base_and_by_nothing_else():
    base = text_of("base.html")
    assert len(re.findall(r'<script src="/static/confirm\.js\?v=\{\{ asset_v \}\}"[^>]*\bdefer\b', base)) == 1
    assert base.count("confirm.js") == 1
    others = [p.name for p in TEMPLATES.glob("*.html") if p.name != "base.html" and "confirm.js" in p.read_text(encoding="utf-8")]
    assert others == []


def test_no_page_script_asks_with_the_browsers_own_confirm_any_more():
    for name in ("comments.js", "chat-panels.js", "confirm.js", "ui.js"):
        code = (STATIC / name).read_text(encoding="utf-8")
        assert "window.confirm(" not in code and not re.search(r"(?<![.\w])confirm\(", code), name
    assert "data-confirm" not in (STATIC / "comments.js").read_text(encoding="utf-8").replace("// ", "").split("\n", 1)[1]
    assert "data-confirm" not in (STATIC / "chat-panels.js").read_text(encoding="utf-8").split("deleting asks first")[-1]


def test_the_dialog_covers_forms_buttons_and_links_and_builds_itself():
    code = (STATIC / "confirm.js").read_text(encoding="utf-8")
    for needle in ("form[data-confirm]", "button[data-confirm]", "a[data-confirm]", "data-confirm-title", "data-confirm-action",
                   '"Are you sure?"', '"Delete"', "createElement(\"dialog\")", "showModal", "requestSubmit"):
        assert needle in code, needle
    assert "innerHTML" not in code                           # what a page names (a chat title) goes in as text only
    assert "class=\"modal\"" in code.replace("'", '"') or 'className = "modal' in code    # Skills' look, reused


def test_the_dialog_reuses_the_modal_styles_every_page_already_loads():
    base, skills = text_of("base.html"), (STATIC / "skills.css").read_text(encoding="utf-8")
    assert '"skills"' in base and "dialog.modal" in skills and ".modal-foot" in skills


# ---- banners show once, and undo --------------------------------------------------------------------------------
def test_a_result_banner_removes_itself_from_the_address_so_a_refresh_does_not_replay_it():
    code = (STATIC / "ui.js").read_text(encoding="utf-8")
    assert "replaceState" in code and all(key in code for key in ('"message"', '"error"', '"sig"'))


def test_archiving_a_workspace_offers_undo_because_restoring_is_the_same_post():
    markup = asking("workspace_manage.html", 'action="/workspace/archive"')
    assert "data-undo-action=" in markup and "data-undo-fields=" in markup and "data-undo-label=" in markup
    assert "archived=0" in markup


def test_turning_a_person_off_has_no_undo_because_it_also_ends_calendars_and_keys():
    assert "data-undo" not in asking("users.html", 'action="/admin/users/{{ u.id }}/active"')


def test_ui_js_runs_the_undo_through_the_existing_toast_not_a_second_one():
    code = (STATIC / "ui.js").read_text(encoding="utf-8")
    assert "data-undo-action" in code and "banner-close" in code
    assert "data-undo" not in (STATIC / "confirm.js").read_text(encoding="utf-8")


# ---- syntax --------------------------------------------------------------------------------------------------------
@pytest.mark.skipif(shutil.which("node") is None, reason="node is not installed")
@pytest.mark.parametrize("name", ["confirm.js", "ui.js", "comments.js", "chat-panels.js"])
def test_the_scripts_pass_node_check(name):
    done = subprocess.run(["node", "--check", str(STATIC / name)], capture_output=True, text=True)
    assert done.returncode == 0, done.stderr
