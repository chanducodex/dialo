"""Skills: saved ways of asking, run with a slash command (for example /deal-risk).

A skill has a name, a command and a prompt that may use {meeting}, {account} and {period}. Built-in skills
come with Dialo, admins publish team skills, and everyone can save their own. When the same command exists
more than once, your own wins, then the team's, then the built-in.
"""
from __future__ import annotations

import re
import sqlite3
import threading
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

COMMAND = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,28}[a-z0-9])?")
MAX_NAME, MAX_BODY = 60, 450                  # bodies fit every Ask box (500 characters) once expanded
MAX_OWN = 50
PLACEHOLDERS = ("meeting", "account", "period")
DEFAULTS = {"meeting": "my most recent customer meeting", "account": "my accounts", "period": "the last 7 days"}
SCHEMA = """
CREATE TABLE IF NOT EXISTS skills (
    id INTEGER PRIMARY KEY AUTOINCREMENT, owner_id INTEGER, scope TEXT NOT NULL, name TEXT NOT NULL,
    command TEXT NOT NULL, body TEXT NOT NULL, updated_at TEXT NOT NULL);
CREATE UNIQUE INDEX IF NOT EXISTS skills_command ON skills (scope, IFNULL(owner_id, 0), command);
"""


@dataclass(frozen=True)
class Skill:
    id: int                       # 0 for built-ins
    scope: str                    # builtin | team | personal
    owner_id: int | None
    name: str
    command: str
    body: str


BUILTINS = (
    Skill(0, "builtin", None, "Recap", "recap",
          "Recap {meeting} in five short bullets: who was there, what they need, what was decided, and what happens next."),
    Skill(0, "builtin", None, "Follow-up email", "follow-up",
          "Draft a short follow-up email to the customer after {meeting}: thank them, restate their needs and what we "
          "agreed, and list next steps with owners and dates. Plain text, under 180 words."),
    Skill(0, "builtin", None, "Deal risk", "deal-risk",
          "What are the biggest risks on {account} right now? For each: the evidence with a quote, how serious it is, "
          "and one concrete action to reduce it."),
    Skill(0, "builtin", None, "Competitors", "competitors",
          "Which competitors came up in {period}, in which deals, what was said about them, and how should we respond?"),
    Skill(0, "builtin", None, "Objections", "objections",
          "List the customer objections raised in {period}, grouped by theme, with a quote for each and a suggested response."),
    Skill(0, "builtin", None, "Next steps", "next-steps",
          "List every next step and action item from {period}: what, who owns it, and when it's due. Flag anything "
          "without an owner or a date."),
)


def clean_skill(name: str, command: str, body: str) -> tuple[str, str, str] | str:
    """(name, command, body) ready to save, or a message saying what to fix."""
    name, body = " ".join((name or "").split())[:MAX_NAME], (body or "").strip()
    command = (command or "").strip().lower().lstrip("/")
    if not name:
        return "Give the skill a name."
    if not COMMAND.fullmatch(command):
        return "The command is 1 to 30 lowercase letters, digits or dashes, like deal-risk."
    if not body or len(body) > MAX_BODY:
        return f"Write the prompt (at most {MAX_BODY} characters)."
    unknown = set(re.findall(r"\{([a-z_]+)\}", body)) - set(PLACEHOLDERS)
    if unknown:
        return "The prompt can only use {meeting}, {account} and {period}."
    return name, command, body


def fill(body: str, values: dict | None = None) -> str:
    """The prompt with its placeholders filled; plain replacement, so nothing else in it is interpreted."""
    filled = {**DEFAULTS, **{k: v for k, v in (values or {}).items() if v}}
    for key in PLACEHOLDERS:
        body = body.replace("{" + key + "}", filled[key])
    return body


def split_command(text: str) -> tuple[str, str] | None:
    """'/deal-risk  for Acme' -> ('deal-risk', 'for Acme'); None when the text doesn't start with a command."""
    match = re.match(r"/([a-z0-9][a-z0-9-]{0,29})(?:\s+(.*))?$", (text or "").strip(), re.S)
    return (match.group(1), (match.group(2) or "").strip()) if match else None


def _skill(row: tuple) -> Skill:
    return Skill(row[0], row[2], row[1], row[3], row[4], row[5])


class SkillStore:
    def __init__(self, path: Path) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        self._db = sqlite3.connect(str(path), check_same_thread=False, timeout=10)
        with self._lock, self._db:
            self._db.executescript(SCHEMA)

    def _rows(self, sql: str, params: tuple = ()) -> list[tuple]:
        with self._lock:
            return self._db.execute(sql, params).fetchall()

    def own(self, user_id: int) -> list[Skill]:
        return [_skill(r) for r in self._rows("SELECT id, owner_id, scope, name, command, body FROM skills WHERE "
                                              "scope = 'personal' AND owner_id = ? ORDER BY command", (user_id,))]

    def team(self) -> list[Skill]:
        return [_skill(r) for r in self._rows("SELECT id, owner_id, scope, name, command, body FROM skills WHERE "
                                              "scope = 'team' ORDER BY command")]

    def visible(self, user_id: int) -> list[Skill]:
        """Every skill this person can run, one per command: their own, then the team's, then built-in."""
        chosen: dict[str, Skill] = {}
        for skill in (*BUILTINS, *self.team(), *self.own(user_id)):
            chosen = {**chosen, skill.command: skill}
        return sorted(chosen.values(), key=lambda s: s.command)

    def find(self, user_id: int, command: str) -> Skill | None:
        return next((s for s in self.visible(user_id) if s.command == command), None)

    def get(self, skill_id: int) -> Skill | None:
        found = self._rows("SELECT id, owner_id, scope, name, command, body FROM skills WHERE id = ?", (skill_id,))
        return _skill(found[0]) if found else None

    def add(self, user_id: int, name: str, command: str, body: str, team: bool = False) -> Skill | str:
        if not team and len(self.own(user_id)) >= MAX_OWN:
            return f"You can save at most {MAX_OWN} skills."
        scope, owner = ("team", None) if team else ("personal", user_id)
        try:
            with self._lock, self._db:
                cursor = self._db.execute("INSERT INTO skills (owner_id, scope, name, command, body, updated_at) "
                                          "VALUES (?, ?, ?, ?, ?, ?)", (owner, scope, name, command, body,
                                                                        datetime.now(timezone.utc).isoformat()))
        except sqlite3.IntegrityError:
            return f"There's already a {'team' if team else 'saved'} skill called /{command}."
        return self.get(int(cursor.lastrowid))

    def update(self, skill_id: int, name: str, command: str, body: str) -> bool | str:
        try:
            with self._lock, self._db:
                cursor = self._db.execute("UPDATE skills SET name = ?, command = ?, body = ?, updated_at = ? "
                                          "WHERE id = ?", (name, command, body, datetime.now(timezone.utc).isoformat(),
                                                           skill_id))
        except sqlite3.IntegrityError:
            return f"There's already a skill called /{command}."
        return cursor.rowcount == 1

    def delete(self, skill_id: int) -> bool:
        with self._lock, self._db:
            return self._db.execute("DELETE FROM skills WHERE id = ?", (skill_id,)).rowcount == 1


def may_change(skill: Skill | None, user) -> bool:
    """Your own skills are yours to change; team skills are the admins'; built-ins nobody's."""
    if skill is None or skill.scope == "builtin":
        return False
    return skill.owner_id == user.id if skill.scope == "personal" else user.can("users.manage")


def expand(store: SkillStore, user_id: int, text: str, values: dict | None = None) -> tuple[str, Skill | None]:
    """A question starting with /command becomes that skill's prompt (anything after the command is kept
    as extra instructions). Anything else comes back unchanged."""
    parts = split_command(text)
    skill = store.find(user_id, parts[0]) if parts else None
    if skill is None:
        return text, None
    prompt = fill(skill.body, values)
    return (f"{prompt}\n\n{parts[1]}" if parts[1] else prompt), skill
