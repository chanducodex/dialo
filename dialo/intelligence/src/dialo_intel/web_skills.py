"""Skills page: save the way you like a question asked, then run it from any Ask box with a slash.

Everyone keeps their own skills; admins publish team skills everyone can run. Typing "/" in Chat or an
Ask box lists the skills you can run (static/skills.js); without JavaScript, a question that starts with
/command is expanded on the server.

The page lists your skills, the team's and the built-in ones. New, Edit and Customize open one drawer with the
skill's form; Delete asks first. Each of those asks the server for the page with the drawer (or the question)
already open (?new, ?edit, ?customize, ?delete), so they work without script; with script they open in place.
A save the server refuses comes back in the open drawer with what was typed and what to fix.
"""
from __future__ import annotations

from dataclasses import dataclass, replace

from fastapi import APIRouter, Form, Request
from fastapi.responses import HTMLResponse

from dialo_intel.accounts import Accounts
from dialo_intel.config import Settings
from dialo_intel.service import DialoService
from dialo_intel.skills_store import (BUILTINS, DEFAULTS, MAX_BODY, MAX_OWN, Skill, SkillStore, clean_skill, expand,
                                      may_change)
from dialo_intel.web_common import Pages, current_user, go
from dialo_intel.web_meetings import MeetingAccess

NO_SKILL = "That skill doesn't exist, or you can't change it."
ECHO_MAX = 4 * MAX_BODY          # a refused form comes back with at most this much of each thing typed


@dataclass(frozen=True)
class Draft:
    """What the skill drawer holds: a new skill, a change to one, or a built-in to make your own. `open` says the
    page opens with the drawer showing; `error` says what to fix when a save was refused."""
    mode: str = "new"            # new | edit | customize
    action: str = "/skills"
    subject: str = ""            # the command the drawer's title names (Edit /x, Customize /x)
    name: str = ""
    command: str = ""
    body: str = ""
    team: bool = False
    error: str = ""
    open: bool = False

    @property
    def field(self) -> str:
        return problem_field(self.error)


def problem_field(problem: str) -> str:
    """The field a refusal from clean_skill or the store is about ("" when it is about none), so the form marks it."""
    text = problem.lower()
    if "prompt" in text:
        return "body"
    if "command" in text or "called /" in text:
        return "command"
    return "name" if "name" in text else ""


def sent_back(draft: Draft, name: str, command: str, body: str, error: str) -> Draft:
    """The drawer again, open, with what was typed and what to fix: a refused save loses nothing."""
    return replace(draft, name=name[:ECHO_MAX], command=command[:ECHO_MAX], body=body[:ECHO_MAX], error=error, open=True)


def editing(skill: Skill) -> Draft:
    return Draft(mode="edit", action=f"/skills/{skill.id}/edit", subject=skill.command, name=skill.name,
                 command=skill.command, body=skill.body, open=True)


def customizing(skill: Skill) -> Draft:
    """A built-in skill copied into a new one of your own, same command, so yours replaces it."""
    return Draft(mode="customize", subject=skill.command, name=skill.name, command=skill.command, body=skill.body,
                 open=True)


def asked_for(store: SkillStore, user, edit: int, customize: str, new: str) -> Draft:
    """The drawer a link asked for: ?edit=<id> (yours to change), ?customize=<built-in command>, ?new=1 or ?new=team.
    Anything else gives the empty, closed drawer that the page's buttons open."""
    found = store.get(edit) if edit else None
    if may_change(found, user):
        return editing(found)
    builtin = next((s for s in BUILTINS if s.command == customize), None) if customize else None
    if builtin is not None:
        return customizing(builtin)
    return Draft(team=new == "team" and user.can("users.manage"), open=bool(new))


def skill_list(store: SkillStore, user) -> list[dict]:
    """What the "/" suggestion list in the browser needs (this person's runnable skills)."""
    if user is None:
        return []
    return [{"command": s.command, "name": s.name, "body": s.body, "scope": s.scope} for s in store.visible(user.id)]


def expand_question(store: SkillStore, user, text: str, values: dict | None = None) -> str:
    """For Ask handlers: '/deal-risk' at the start of a question becomes the skill's prompt."""
    return expand(store, user.id, text, values)[0]


def skills_router(service: DialoService, accounts: Accounts, settings: Settings, page: Pages,
                  access: MeetingAccess, store: SkillStore | None = None) -> APIRouter:
    router = APIRouter(prefix="/skills")
    skills = store or SkillStore(settings.data_dir / "dialo.db")
    # every page with an Ask box reads this person's skills for the "/" list
    page.templates.env.globals["skills_for"] = lambda user: skill_list(skills, user)

    def show(request: Request, draft: Draft, deleting: Skill | None = None, status_code: int = 200) -> HTMLResponse:
        user = current_user(request)
        return page(request, "skills.html", status_code=status_code, own=skills.own(user.id), team=skills.team(),
                    builtins=BUILTINS, draft=draft, deleting=deleting, can_publish=user.can("users.manage"),
                    max_body=MAX_BODY, max_own=MAX_OWN, defaults=DEFAULTS)

    @router.get("", response_class=HTMLResponse)
    def skills_page(request: Request, edit: int = 0, customize: str = "", new: str = "", delete: int = 0):
        user = current_user(request)
        doomed = skills.get(delete) if delete else None
        return show(request, asked_for(skills, user, edit, customize, new),
                    deleting=doomed if may_change(doomed, user) else None)

    @router.post("")
    def create(request: Request, name: str = Form(""), command: str = Form(""), body: str = Form(""),
               team: str = Form("")):
        user = current_user(request)
        publish = team == "on" and user.can("users.manage")
        cleaned = clean_skill(name, command, body)
        made = cleaned if isinstance(cleaned, str) else skills.add(user.id, *cleaned, team=publish)
        if isinstance(made, str):
            return show(request, sent_back(Draft(team=publish), name, command, body, made), status_code=400)
        return go("/skills", message=f"Saved /{made.command}{' for the whole team' if publish else ''}.")

    @router.post("/{skill_id}/edit")
    def edit(request: Request, skill_id: int, name: str = Form(""), command: str = Form(""), body: str = Form("")):
        found = skills.get(skill_id)
        if not may_change(found, current_user(request)):
            return go("/skills", error=NO_SKILL)
        cleaned = clean_skill(name, command, body)
        done = cleaned if isinstance(cleaned, str) else skills.update(skill_id, *cleaned)
        if isinstance(done, str):
            return show(request, sent_back(editing(found), name, command, body, done), status_code=400)
        return go("/skills", message=f"Saved /{cleaned[1]}.") if done else go("/skills", error=NO_SKILL)

    @router.post("/{skill_id}/publish")
    def publish(request: Request, skill_id: int):
        user, found = current_user(request), skills.get(skill_id)
        if not user.can("users.manage") or found is None or found.scope != "personal" or found.owner_id != user.id:
            return go("/skills", error=NO_SKILL)
        made = skills.add(user.id, found.name, found.command, found.body, team=True)
        if isinstance(made, str):
            return go("/skills", error=made)
        return go("/skills", message=f"/{made.command} is now a team skill everyone can run.")

    @router.post("/{skill_id}/delete")
    def delete(request: Request, skill_id: int):
        found = skills.get(skill_id)
        if not may_change(found, current_user(request)) or not skills.delete(skill_id):
            return go("/skills", error=NO_SKILL)
        return go("/skills", message=f"Skill deleted: /{found.command}.")

    return router
