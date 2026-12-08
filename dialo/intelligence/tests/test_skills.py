"""Skills: saved prompts run with a slash, yours over the team's over built-in, admins publish team skills."""
import json
import re
from types import SimpleNamespace
from html import unescape
from pathlib import Path

import pytest

from dialo_intel.chat_store import ChatStore
from dialo_intel.skills_store import (BUILTINS, MAX_BODY, SkillStore, clean_skill, expand, fill, may_change,
                                      split_command)
from dialo_intel.web_chat import chat_router
from dialo_intel.web_common import Pages, make_templates
from dialo_intel.web_meetings import MeetingAccess
from dialo_intel.web_skills import expand_question, problem_field, skills_router
from tests.fakes import ORIGIN, World
from tests.test_chat import ChatLlm

ADMIN, SAM = "admin@example.test", "sam@example.test"
STATIC = Path(__file__).resolve().parents[1] / "src" / "dialo_intel" / "static"
OPEN = re.compile(r"\sopen[\s>]")


# ---- building blocks ---------------------------------------------------------------------------------
@pytest.mark.parametrize("args, problem", [
    (("", "x", "body"), "name"), (("N", "Bad Command", "b"), "command"), (("N", "-x", "b"), "command"),
    (("N", "x" * 31, "b"), "command"), (("N", "ok", ""), "prompt"), (("N", "ok", "x" * (MAX_BODY + 1)), "prompt"),
    (("N", "ok", "Use {secret} please"), "{meeting}"),
])
def test_bad_skills_say_what_to_fix(args, problem):
    found = clean_skill(*args)
    assert isinstance(found, str) and problem in found.lower() or problem in found


def test_good_skills_are_tidied():
    assert clean_skill("  Pricing   check ", "/Pricing-2", " List objections in {period}. ") == (
        "Pricing check", "pricing-2", "List objections in {period}.")


def test_placeholders_fill_and_nothing_else_is_interpreted():
    assert fill("Risks on {account} over {period}; keep {{literal}}", {"account": "acme.example"}) == \
        "Risks on acme.example over the last 7 days; keep {{literal}}"
    assert fill("{meeting}", {"meeting": ""}) == "my most recent customer meeting"


@pytest.mark.parametrize("text, parts", [("/deal-risk", ("deal-risk", "")), ("  /recap  focus on pricing ", ("recap", "focus on pricing")),
                                         ("/recap\nmore", ("recap", "more")), ("what /recap", None), ("/Bad", None), ("", None)])
def test_commands_only_count_at_the_start(text, parts):
    assert split_command(text) == parts


def test_yours_beat_the_teams_which_beat_built_in(tmp_path):
    store = SkillStore(tmp_path / "s.db")
    assert store.find(1, "recap").scope == "builtin"
    store.add(9, "Team recap", "recap", "Team recap of {meeting}.", team=True)
    assert store.find(1, "recap").name == "Team recap"
    store.add(1, "My recap", "recap", "Mine: {meeting}.")
    assert store.find(1, "recap").name == "My recap" and store.find(2, "recap").name == "Team recap"
    text, skill = expand(store, 1, "/recap and keep it short", {"meeting": "Acme call"})
    assert text == "Mine: Acme call.\n\nand keep it short" and skill.name == "My recap"
    assert expand(store, 1, "/nope tell me", {}) == ("/nope tell me", None)
    assert expand(store, 1, "plain question", {}) == ("plain question", None)


def test_the_store_refuses_duplicates_and_scopes_changes(tmp_path):
    store = SkillStore(tmp_path / "s.db")
    mine = store.add(1, "A", "a", "b")
    assert isinstance(store.add(1, "A2", "a", "b"), str) and not isinstance(store.add(2, "A", "a", "b"), str)
    team = store.add(1, "T", "t", "b", team=True)
    admin = type("U", (), {"id": 1, "can": lambda self, p: True})()
    member = type("U", (), {"id": 2, "can": lambda self, p: False})()
    assert may_change(mine, admin) and not may_change(mine, member)
    assert may_change(team, admin) and not may_change(team, member) and not may_change(BUILTINS[0], admin)
    assert isinstance(store.update(mine.id, "A", "t2", "b"), bool) and store.get(mine.id).command == "t2"
    assert store.delete(mine.id) and store.get(mine.id) is None
    for n in range(50):
        assert not isinstance(store.add(3, f"n{n}", f"c{n}", "b"), str)
    assert "at most" in store.add(3, "one more", "more", "b")


def test_the_suggestion_script_never_writes_html():
    script = (STATIC / "skills.js").read_text(encoding="utf-8")
    assert "innerHTML" not in script and "eval(" not in script and "textContent" in script


# ---- the pages ---------------------------------------------------------------------------------------
@pytest.fixture
def world(tmp_path):
    w = World(tmp_path)
    # the same databases the app's own Chat uses (data_dir / dialo.db), so either router sees the same skills
    w.skills, w.chats = SkillStore(tmp_path / "dialo.db"), ChatStore(tmp_path / "dialo.db")
    page, access = Pages(make_templates()), MeetingAccess(w.service, w.accounts)
    w.page = page
    w.app.include_router(skills_router(w.service, w.accounts, w.settings, page, access, w.skills))
    w.app.include_router(chat_router(w.service, w.accounts, w.settings, page, access, w.chats, w.skills))
    w.service.ask_llm = ChatLlm()
    return w


def save(browser, **fields):
    form = {"name": "Pricing", "command": "pricing", "body": "List pricing objections in {period}.", **fields}
    return unescape(browser.post("/skills", data=form, headers=ORIGIN).text)


def test_people_save_their_own_skills_and_admins_publish_team_skills(world):
    admin = world.client(ADMIN)
    assert "/deal-risk" in admin.get("/skills").text
    assert "Saved /pricing for the whole team" in save(admin, team="on")
    sam = world.client(SAM)
    assert "Saved /mine." in save(sam, command="mine", team="on")        # members can't publish: it's theirs
    sam_id = world.accounts.users.by_email(SAM).id
    assert [s.command for s in world.skills.own(sam_id)] == ["mine"] and [s.command for s in world.skills.team()] == ["pricing"]
    team_id = world.skills.team()[0].id
    for action in ("edit", "delete"):
        assert "can't change it" in unescape(sam.post(f"/skills/{team_id}/{action}", data={"name": "x", "command": "x",
                                                                                          "body": "x"}, headers=ORIGIN).text)
    mine_id = world.skills.own(sam_id)[0].id
    assert "can't change it" in unescape(sam.post(f"/skills/{mine_id}/publish", headers=ORIGIN).text)
    assert "Skill deleted" in unescape(sam.post(f"/skills/{mine_id}/delete", headers=ORIGIN).text)


def test_admins_can_publish_their_own_skill(world):
    admin = world.client(ADMIN)
    save(admin, command="mine")
    own = world.skills.own(world.accounts.users.by_email(ADMIN).id)[0]
    assert "team skill everyone can run" in unescape(admin.post(f"/skills/{own.id}/publish", headers=ORIGIN).text)
    assert [s.command for s in world.skills.team()] == ["mine"]


def test_ask_boxes_list_the_skills_you_can_run(world):
    admin = world.client(ADMIN)
    save(admin, command="pricing")
    user = world.accounts.users.by_email(ADMIN)
    stub = SimpleNamespace(url=SimpleNamespace(path="/chat"), query_params={})
    html = world.page.templates.env.get_template("chat.html").render(
        request=stub, user=user, menu=[], message="", error="", chats=[], chat=None, messages=[], attachments=[],
        context={"account": "acme.example"}, context_label="Account acme.example", suggestions=(), max_kb=200)
    found = re.search(r"data-skills='([^']*)'", html)
    listed = json.loads(unescape(found.group(1)))
    assert {"pricing", "recap", "deal-risk"} <= {s["command"] for s in listed}
    assert 'data-skill-account="acme.example"' in html and "/static/skills.js" in html


def test_a_slash_in_chat_runs_the_skill(world):
    admin = world.client(ADMIN)
    done = admin.post("/chat/send", data={"question": "/recap keep it short", "meeting": "6"}, headers=ORIGIN,
                      follow_redirects=False)
    sent = world.service.ask_llm.calls[-1]["stdin_text"]
    assert sent.startswith("QUESTION:\nRecap ") and "keep it short" in sent and "{meeting}" not in sent
    chat_id = int(done.headers["location"].split("#")[0].rsplit("/", 1)[1])
    assert world.chats.chat(world.accounts.users.by_email(ADMIN).id, chat_id).title == "Recap"


def test_expand_question_is_ready_for_other_ask_boxes(world):
    world.client(ADMIN)
    admin = world.accounts.users.by_email(ADMIN)
    assert expand_question(world.skills, admin, "/competitors").startswith("Which competitors came up in the last 7 days")
    assert expand_question(world.skills, admin, "Just a question") == "Just a question"


# ---- the Skills page: rows with their actions, one drawer to create and edit, a modal to delete --------------------
def dialog_of(html: str, dialog_id: str) -> tuple[str, str]:
    """(the dialog's opening tag, what is inside it)"""
    found = re.search(rf'(<dialog id="{dialog_id}"[^>]*>)(.*?)</dialog>', html, re.S)
    return found.group(1), found.group(2)


def field(html: str, name: str) -> str:
    return re.search(rf'<(?:input|textarea)[^>]*name="{name}"[^>]*>', html).group(0)


def section(html: str, title_id: str) -> str:
    return re.search(rf'<section[^>]*aria-labelledby="{title_id}"[^>]*>(.*?)</section>', html, re.S).group(1)


def own_skill(world, email: str):
    return world.skills.own(world.accounts.users.by_email(email).id)[0]


def notice(html: str) -> str:
    """The page's success banner (the frame's notice, whatever else it is dressed in)."""
    found = re.search(r'<div class="banner ok[^"]*"[^>]*>(.*?)</div>', html, re.S)
    return unescape(found.group(1)) if found else ""


def browsers(world):
    """(admin, Sam): the admin signs in first, so the admin is the one who set Dialo up."""
    return world.client(ADMIN), world.client(SAM)


def test_new_skill_is_a_header_button_that_opens_a_drawer(world):
    admin, sam = browsers(world)
    html = sam.get("/skills").text
    head = re.search(r'<div class="pagehead skills-head">(.*?)<section', html, re.S).group(1)
    button = re.search(r'<button[^>]*data-skill-open="new"[^>]*>', head).group(0)
    assert 'class="btn small skill-new"' in button and 'aria-controls="skill-sheet"' in button and 'aria-haspopup="dialog"' in button
    assert 'form="skill-open" name="new" value="1"' in button and "New skill</span></button>" in head
    assert '<form id="skill-open" method="get" action="/skills" hidden></form>' in html    # the same button, no script
    tag, sheet = dialog_of(html, "skill-sheet")
    assert 'class="sheet"' in tag and 'aria-labelledby="skill-sheet-title"' in tag and not OPEN.search(tag)
    assert '<h2 id="skill-sheet-title" data-skill-title>New skill</h2>' in sheet
    assert re.search(r'<form method="post" action="/skills" class="field-form skill-form sheet-form"', sheet)
    for key, label in (("name", "Name"), ("command", "Command"), ("body", "Prompt")):
        assert re.search(rf'<label for="skill-{key}">{label}', sheet), key
        assert f'id="skill-{key}"' in field(sheet, key) and "required" in field(sheet, key)
    assert '<span class="input-group slash-input"><span class="addon" aria-hidden="true">/</span><input' in sheet       # "/" before the command
    hint = re.search(r'<p[^>]*id="skill-body-hint"[^>]*>(.*?)</p>', sheet, re.S).group(1)
    assert all(f"<code>{{{key}}}</code>" in hint for key in ("meeting", "account", "period"))
    assert 'aria-describedby="skill-body-hint"' in field(sheet, "body")
    assert 'name="team"' not in sheet                                       # only admins share with the team
    foot = re.search(r'<div class="sheet-foot">(.*?)</div>', sheet, re.S).group(1)
    assert re.search(r'<button class="btn ghost" type="submit" form="skill-sheet-dismiss">Cancel</button>\s*'
                     r'<button class="btn" type="submit">Save</button>', foot)
    assert re.search(r'<button class="btn quiet icon small sheet-close" type="submit" form="skill-sheet-dismiss" aria-label="Close"', sheet)
    assert '<form method="dialog" id="skill-sheet-dismiss"></form>' in sheet
    admin_sheet = dialog_of(admin.get("/skills").text, "skill-sheet")[1]
    share = re.search(r'<label class="skill-switch" data-skill-share>(.*?)</label>', admin_sheet, re.S).group(1)
    switch = re.search(r"<input[^>]*>", share).group(0)                  # the shared switch, its words to its right
    assert 'type="checkbox" role="switch" name="team"' in switch and "checked" not in switch
    assert 'aria-labelledby="skill-share-label"' in switch and 'aria-describedby="skill-share-hint"' in switch
    assert '<span id="skill-share-label">Share with the team</span>' in share and 'id="skill-share-hint"' in share
    css = (STATIC / "skills.css").read_text(encoding="utf-8")
    rule = re.search(r'\.skill-form \.skill-switch input\[role="switch"\] \{([^}]*)\}', css).group(1)
    assert "width:revert-layer" in rule and "height:revert-layer" in rule and "display:revert-layer" in rule
    assert re.search(r"label\.skill-switch \{[^}]*display:flex[^}]*cursor:pointer", css)


def test_the_skills_page_has_no_inline_script(world):
    html = world.client(ADMIN).get("/skills?new=1").text
    assert not re.search(r"\son[a-z]+\s*=", html)
    assert all('src="' in tag for tag in re.findall(r"<script[^>]*>", html))


def test_empty_lists_say_what_to_do_next(world):
    admin, sam = browsers(world)
    page = sam.get("/skills").text
    own = section(page, "own-title")
    assert "No skills yet." in own
    assert re.search(r'<button[^>]*data-skill-open="new"[^>]*>.*?Create your first skill', own, re.S)
    assert "haven't shared any yet" in unescape(section(page, "team-title"))
    team = section(admin.get("/skills").text, "team-title")
    assert re.search(r'<button[^>]*name="new" value="team"[^>]*data-team="on"', team)


def test_rows_have_the_same_labelled_icon_actions(world):
    admin, sam = browsers(world)
    save(admin)
    save(admin, command="team-pr", team="on")
    mine, html = own_skill(world, ADMIN), admin.get("/skills").text
    own = section(html, "own-title")
    edit = re.search(r'<button[^>]*aria-label="Edit /pricing"[^>]*>', own).group(0)
    assert 'data-skill-open="edit"' in edit and f'data-action="/skills/{mine.id}/edit"' in edit
    assert 'data-tooltip="Edit"' in edit and f'name="edit" value="{mine.id}"' in edit and 'data-title="Edit /pricing"' in edit
    assert 'data-name="Pricing"' in edit and 'data-body="List pricing objections in {period}."' in edit
    delete = re.search(r'<button[^>]*aria-label="Delete /pricing"[^>]*>', own).group(0)
    assert "data-skill-delete" in delete and f'data-action="/skills/{mine.id}/delete"' in delete
    assert 'data-tooltip="Delete"' in delete and f'name="delete" value="{mine.id}"' in delete and 'aria-controls="skill-delete"' in delete
    assert re.search(rf'action="/skills/{mine.id}/publish"[^>]*>\s*<button[^>]*aria-label="Share /pricing with the team"', own)
    team = section(html, "team-title")
    assert 'aria-label="Edit /team-pr"' in team and 'aria-label="Delete /team-pr"' in team
    sam_team = section(sam.get("/skills").text, "team-title")
    assert "/team-pr" in sam_team and "data-skill-open" not in sam_team and "data-skill-delete" not in sam_team


def test_rows_are_compact_one_line_each_with_quiet_small_actions(world):
    admin, _sam = browsers(world)
    save(admin)
    html = admin.get("/skills").text
    row = re.search(r'<li class="skill-row">(.*?)</li>', section(html, "own-title"), re.S).group(1)
    assert re.search(r'<div class="skill-title"><code class="skill-cmd">/pricing</code><span class="skill-name">Pricing</span>', row)
    assert '<p class="skill-body muted small" title="List pricing objections in {period}.">' in row
    actions = re.search(r'<div class="skill-acts">(.*?)</div>', row, re.S).group(1)
    assert re.findall(r'<button class="([^"]*)"', actions) == ["btn quiet icon small", "btn quiet icon small",
                                                              "btn quiet icon small skill-danger"]
    assert all('data-align="end"' in tag for tag in re.findall(r"<button[^>]*>", actions))
    for button in re.findall(r'<button class="btn[^"]*skill-new"', html):   # header and empty states: small buttons
        assert "btn small" in button, button
    css = (STATIC / "skills.css").read_text(encoding="utf-8")
    assert re.search(r"ul\.skill-list \{ list-style:none; margin:0; padding:0; \}", css)
    body = re.search(r"\.skill-body \{([^}]*)\}", css).group(1)
    assert "white-space:nowrap" in body and "text-overflow:ellipsis" in body
    assert ".skill-new { white-space:nowrap; }" in css


def test_the_page_styles_never_size_icons_or_buttons_up():
    css = (STATIC / "skills.css").read_text(encoding="utf-8")
    assert not re.search(r"svg[^{]*\{", css)                                # icons keep the shared size
    for size in re.findall(r"font-size:(\d+)px", css):
        assert int(size) <= 14, size
    for rule in re.findall(r"\.btn[^{]*\{([^}]*)\}", css):
        for size in re.findall(r"(?:width|height):(\d+)px", rule):
            assert int(size) <= 40, rule                                     # 28 px with a mouse, 40 px on touch


def test_the_edit_link_opens_the_drawer_filled_in_even_without_script(world):
    admin, sam = browsers(world)
    save(sam)
    mine = own_skill(world, SAM)
    tag, sheet = dialog_of(sam.get(f"/skills?edit={mine.id}").text, "skill-sheet")
    assert OPEN.search(tag) and "Edit /pricing</h2>" in sheet
    assert re.search(rf'<form method="post" action="/skills/{mine.id}/edit"', sheet)
    assert 'value="Pricing"' in field(sheet, "name") and 'value="pricing"' in field(sheet, "command")
    assert ">List pricing objections in {period}.</textarea>" in sheet
    # someone else's skill: the drawer stays shut, even for an admin
    assert not OPEN.search(dialog_of(admin.get(f"/skills?edit={mine.id}").text, "skill-sheet")[0])
    save(admin)
    sheet = dialog_of(admin.get(f"/skills?edit={own_skill(world, ADMIN).id}").text, "skill-sheet")[1]
    assert re.search(r"<label class=\"skill-switch\" data-skill-share hidden>", sheet)   # an edit doesn't re-share


def test_a_refused_save_reopens_the_drawer_with_what_was_typed(world):
    _admin, sam = browsers(world)
    response = sam.post("/skills", data={"name": "My pricing", "command": "Bad Command", "body": "Prices in {period}"},
                        headers=ORIGIN)
    assert response.status_code == 400
    tag, sheet = dialog_of(response.text, "skill-sheet")
    assert OPEN.search(tag) and re.search(r'<form method="post" action="/skills"', sheet)
    alert = re.search(r'<div class="banner err" role="alert" id="skill-error" data-skill-error>(.*?)</div>', sheet, re.S)
    assert "lowercase letters" in alert.group(1)
    command = field(sheet, "command")
    assert 'value="Bad Command"' in command and 'aria-invalid="true"' in command and "skill-error" in command
    assert 'value="My pricing"' in field(sheet, "name") and "aria-invalid" not in field(sheet, "name")
    assert ">Prices in {period}</textarea>" in sheet and world.skills.own(world.accounts.users.by_email(SAM).id) == []
    save(sam)
    taken = sam.post("/skills", data={"name": "Again", "command": "pricing", "body": "Another"}, headers=ORIGIN)
    assert taken.status_code == 400 and "already a saved skill called /pricing" in unescape(taken.text)
    assert 'value="Again"' in field(dialog_of(taken.text, "skill-sheet")[1], "name")
    mine = own_skill(world, SAM)
    refused = sam.post(f"/skills/{mine.id}/edit", data={"name": " ", "command": "pricing", "body": "Changed"}, headers=ORIGIN)
    assert refused.status_code == 400
    tag, sheet = dialog_of(refused.text, "skill-sheet")
    assert OPEN.search(tag) and f'action="/skills/{mine.id}/edit"' in sheet and "Edit /pricing</h2>" in sheet
    assert ">Changed</textarea>" in sheet and "Give the skill a name" in sheet and 'aria-invalid="true"' in field(sheet, "name")
    assert world.skills.get(mine.id).body == "List pricing objections in {period}."


@pytest.mark.parametrize("args, name", [(("", "x", "b"), "name"), (("N", "Bad Command", "b"), "command"),
                                        (("N", "ok", ""), "body"), (("N", "ok", "Use {secret}"), "body")])
def test_each_problem_points_at_its_field(args, name):
    assert problem_field(clean_skill(*args)) == name


def test_taken_commands_and_full_lists_point_where_they_should():
    assert problem_field("There's already a saved skill called /pricing.") == "command"
    assert problem_field("You can save at most 50 skills.") == "" and problem_field("") == ""


def test_built_in_skills_can_be_customized(world):
    (_admin, sam), recap = browsers(world), BUILTINS[0]
    builtins = section(sam.get("/skills").text, "builtin-title")
    button = re.search(r'<button[^>]*aria-label="Customize /recap"[^>]*>', builtins).group(0)
    assert 'data-skill-open="customize"' in button and 'data-action="/skills"' in button and 'data-tooltip="Customize"' in button
    assert 'name="customize" value="recap"' in button and 'data-title="Customize /recap"' in button
    assert f'data-name="{recap.name}"' in button and 'data-command="recap"' in button
    assert unescape(re.search(r'data-body="([^"]*)"', button).group(1)) == recap.body
    tag, sheet = dialog_of(sam.get("/skills?customize=recap").text, "skill-sheet")
    assert OPEN.search(tag) and "Customize /recap</h2>" in sheet and re.search(r'<form method="post" action="/skills"', sheet)
    assert f'value="{recap.name}"' in field(sheet, "name") and 'value="recap"' in field(sheet, "command")
    assert f">{recap.body}</textarea>" in unescape(sheet)
    assert not OPEN.search(dialog_of(sam.get("/skills?customize=nope").text, "skill-sheet")[0])
    assert "Saved /recap." in save(sam, name="Recap", command="recap", body="My recap of {meeting}.")
    assert "Replaced by yours" in section(sam.get("/skills").text, "builtin-title")


def test_delete_asks_first_in_a_small_modal(world):
    admin, sam = browsers(world)
    save(sam)
    mine = own_skill(world, SAM)
    tag, modal = dialog_of(sam.get("/skills").text, "skill-delete")
    assert 'class="modal"' in tag and 'role="alertdialog"' in tag and not OPEN.search(tag)
    assert 'aria-labelledby="skill-delete-title"' in tag and 'aria-describedby="skill-delete-text"' in tag
    assert re.search(r'<button class="btn ghost" type="submit" form="skill-delete-dismiss"[^>]*>Cancel</button>\s*'
                     r'<button class="btn danger" type="submit">Delete</button>', modal)
    assert '<form method="dialog" id="skill-delete-dismiss"></form>' in modal
    tag, modal = dialog_of(sam.get(f"/skills?delete={mine.id}").text, "skill-delete")
    assert OPEN.search(tag) and f'<form method="post" action="/skills/{mine.id}/delete"' in modal
    assert "<code data-skill-delete-command>/pricing</code>" in modal and "<strong data-skill-delete-name>Pricing</strong>" in modal
    save(admin, command="team-pr", team="on")
    team_id = world.skills.team()[0].id
    assert not OPEN.search(dialog_of(sam.get(f"/skills?delete={team_id}").text, "skill-delete")[0])   # not Sam's to delete
    modal = dialog_of(admin.get(f"/skills?delete={team_id}").text, "skill-delete")[1]
    assert re.search(r"<span data-skill-delete-team>\s*for everyone on the team</span>", modal)
    done = sam.post(f"/skills/{mine.id}/delete", headers=ORIGIN).text
    assert notice(done) == "Skill deleted: /pricing." and world.skills.get(mine.id) is None


def test_saves_and_changes_say_so_in_the_page_banner(world):
    _admin, sam = browsers(world)
    assert notice(save(sam)) == "Saved /pricing."
    mine = own_skill(world, SAM)
    changed = sam.post(f"/skills/{mine.id}/edit", data={"name": "Pricing", "command": "pricing-2", "body": "x"},
                       headers=ORIGIN)
    assert notice(changed.text) == "Saved /pricing-2."


def test_the_drawer_and_the_modal_live_in_the_page_files():
    script = (STATIC / "skills.js").read_text(encoding="utf-8")
    for needle in ("showModal", '"aria-modal"', "data-skill-open", "data-skill-delete", ".focus()", '"close"', "data-error-id"):
        assert needle in script, needle
    assert "confirm(" not in script and "console.log" not in script
    css = (STATIC / "skills.css").read_text(encoding="utf-8")
    for needle in ("dialog.sheet", "dialog.modal", "::backdrop", ".sheet-foot", "translateX(100%)", ":focus-within"):
        assert needle in css, needle
    assert not re.search(r"#[0-9a-fA-F]{3,8}\b", css)                 # colours come from the theme's variables
    assert "animation:none" in css.split("@media (prefers-reduced-motion: reduce)", 1)[1]
