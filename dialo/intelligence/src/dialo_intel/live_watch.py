"""What the recording planner does with each person's live notetakers on every pass (`RecordingPlanner.watch`).

A notetaker waiting in a lobby, or needing help to get in, puts one notetaker alert under the person's bell per run
(the alert's dedupe key names the run), and emails them once if they asked for that. Teams holds unregistered
notetakers in its lobby under "Suspected threats", and the engine gives up after 15 minutes, so the alert says
where to look. Once the notetaker is in, those alerts are marked read (nothing is left to do, and no browser alert
pops up for them later). A notetaker that got in starts live notes by itself for people who want them in every call
(their choice, else the team default); a meeting whose live notes someone switched on or off is left as it is.
"""
from __future__ import annotations

import logging
import threading

from dialo_intel.email_layout import Section, layout, plain
from dialo_intel.meeting_view import help_alert, lobby_alert, row_title
from dialo_intel.user_tz import person_zone

log = logging.getLogger("dialo.live_watch")
LOBBY = "awaiting_admission"
NEEDS_HELP = frozenset({"needs_help", "needs_human_help"})
ALERTS = ("lobby", "help")


def alert_key(why: str, meeting_id: int, user_id: int) -> str:
    """The bell's dedupe key for one run's lobby or needs-help alert to one person."""
    return f"notetaker:{why}:{int(meeting_id)}:{int(user_id)}"


class LiveWatch:
    def __init__(self, bell, prefs, runner, bot_name: str, mailer=None) -> None:
        self.bell, self.prefs, self.runner, self.bot_name, self.mailer = bell, prefs, runner, bot_name, mailer

    def __call__(self, user, rows: list) -> None:
        """Look at one person's recent meetings; never raises (planning must go on whatever happens here)."""
        for row in rows if isinstance(rows, list) else []:
            try:
                self._look(user, row)
            except Exception as error:          # noqa: BLE001  one bad row never stops the others or the planner
                log.warning("live watch: meeting %s of account %s skipped: %s",
                            (row or {}).get("id") if isinstance(row, dict) else None, getattr(user, "id", None),
                            error.__class__.__name__)

    def _look(self, user, row: dict) -> None:
        if not isinstance(row, dict) or row.get("id") is None or not user.active:
            return
        status = str(row.get("status") or "").lower()
        title = row_title(row, tz=person_zone(user))
        if status == LOBBY:
            self._alert(user, row, "lobby", lobby_alert(title, row.get("platform"), self.bot_name), title)
        elif status in NEEDS_HELP:
            self._alert(user, row, "help", help_alert(title, row.get("platform"), self.bot_name), title)
        elif status == "active":
            self._live_notes(user, row)
            self._admitted(user, int(row["id"]))

    def _alert(self, user, row: dict, why: str, text: str, title: str) -> None:
        meeting_id = int(row["id"])
        added = self.bell.add(user.id, "notetaker", text, meeting_id=meeting_id,
                              dedupe=alert_key(why, meeting_id, user.id))
        if added and why == "lobby" and self.mailer is not None and self.prefs.lobby_email(user.id):
            self.mailer.send_later(user, text, meeting_id, title=title)

    def _admitted(self, user, meeting_id: int) -> None:
        """The notetaker got in: its lobby and needs-help alerts need nobody any more."""
        for why in ALERTS:
            self.bell.mark_read_by_key(user.id, alert_key(why, meeting_id, user.id))

    def _live_notes(self, user, row: dict) -> None:
        if self.runner is None or not self.prefs.live_notes_every_call(user.id):
            return
        meeting_id = int(row["id"])
        if self.runner.store.state(meeting_id) is not None:      # on already, finished, or switched off by someone
            return
        owner = int(row.get("user_id") if row.get("user_id") is not None else user.engine_user_id)
        self.runner.store.turn_on(meeting_id, user.id, owner)
        self.runner.start(meeting_id, owner)
        log.info("live notes started by themselves for meeting %s", meeting_id)


class LobbyMailer:
    """The "admit your notetaker" email, through the emails builder's claim-first send log (once per run)."""

    def __init__(self, worker, base_url: str) -> None:
        self.worker, self.base = worker, base_url.rstrip("/")

    def email(self, user, text: str, meeting_id: int, title: str = ""):
        from dialo_intel.notify import Email

        heading = "Your notetaker is waiting to be let in"
        sections = [Section("What to do", paragraphs=[text])]
        button = ("Open the meeting", f"{self.base}/meetings/{int(meeting_id)}")
        subject = (f"{heading}: {title}" if title else heading)[:200]
        return Email("notetaker", f"lobby:{int(meeting_id)}:{user.id}", (user.email,), subject,
                     layout(heading, "", sections, "", button), plain(heading, "", sections, button))

    def send_later(self, user, text: str, meeting_id: int, title: str = "") -> None:
        if self.worker is None:
            return
        email = self.email(user, text, meeting_id, title)

        def run():
            try:
                self.worker.send(email, [user.email], sent_by="Dialo")
            except Exception as error:          # an email problem must never reach the planner
                log.warning("lobby email %s failed: %s", email.key, error.__class__.__name__)

        threading.Thread(target=run, daemon=True, name="dialo-lobby-email").start()


def build_live_watch(settings, runner, bell, prefs, mention_mailer=None) -> LiveWatch:
    """The app's watcher: the bell's store, the live-notes runner, and email when the app's mail is set up."""
    worker = getattr(mention_mailer, "worker", None)
    mailer = LobbyMailer(worker, getattr(mention_mailer, "base", settings.public_url)) if worker is not None else None
    return LiveWatch(bell, prefs, runner, settings.bot_name, mailer=mailer)
