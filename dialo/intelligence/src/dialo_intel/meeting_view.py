"""What the meetings list and the meeting page show: filters, durations, relative times, the speaker-grouped
transcript (with where to seek in the recording), and the meeting's facts."""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone

from dialo_intel.call_stats import speaker_colours
from dialo_intel.email_layout import action_label
from dialo_intel.engine_client import meeting_ref, platform_name
from dialo_intel.models import Line
from dialo_intel.sharing import meeting_key, meeting_time

GROUP_GAP_MS = 60_000             # a speaker's lines within a minute read as one block
STATUS_LABELS = {"completed": "Done", "active": "Live", "failed": "Failed", "requested": "Starting",
                 "joining": "Joining", "awaiting_admission": "In the lobby", "needs_help": "Needs help", "needs_human_help": "Needs help",
                 "stopping": "Leaving",
                 "scheduled": "Scheduled", "idle": "Planned", "not_recorded": "Not recorded"}
STATUS_TONES = {"completed": "good", "active": "hot", "failed": "bad", "awaiting_admission": "warn",
                "joining": "warn", "requested": "warn", "stopping": "warn", "not_recorded": "bad",
                "needs_help": "warn", "needs_human_help": "warn"}
# Why a notetaker came back with nothing: the engine's completion reasons, in plain words
NOTHING_RECORDED = {
    "awaiting_admission_timeout": "Nobody let the notetaker in from the lobby within 15 minutes",
    "awaiting_admission_rejected": "Someone in the meeting declined to let the notetaker in",
    "join_failure": "The notetaker couldn't join the meeting",
    "startup_alone": "Nobody else was in the meeting when the notetaker arrived",
    "auth_session_missing": "The notetaker needed a sign-in it doesn't have",
    "validation_error": "The meeting link couldn't be used",
}
STOP_REASONS = {
    **NOTHING_RECORDED,
    "stopped": "Stopped from Dialo",
    "left_alone": "Left when everyone else had gone",
    "evicted": "Removed from the meeting by someone in it",
    "max_bot_time_exceeded": "Reached the longest recording time",
}


def ago(when: datetime | None, now: datetime | None = None) -> str:
    """'just now', '12 min ago', '4 h ago', 'yesterday', '3 days ago', or the date."""
    if when is None:
        return ""
    seconds = int(((now or datetime.now(timezone.utc)) - when).total_seconds())
    if seconds < 0:
        return "soon"
    for limit, unit, size in ((60, "", 1), (3600, "min", 60), (86_400, "h", 3600)):
        if seconds < limit:
            return "just now" if not unit else f"{seconds // size} {unit} ago"
    days = seconds // 86_400
    return "yesterday" if days == 1 else f"{days} days ago" if days < 14 else when.strftime("%d %b %Y")


def duration(start: datetime | None, end: datetime | None) -> str:
    if start is None or end is None or end < start:
        return ""
    minutes = round((end - start).total_seconds() / 60)
    return "under 1 min" if minutes < 1 else f"{minutes} min" if minutes < 60 else f"{minutes // 60} h {minutes % 60:02d} min"


def minutes_since(when: datetime | None, now: datetime | None = None) -> float | None:
    """Minutes since a moment (None when it isn't known): how recently a meeting ended."""
    if when is None:
        return None
    return ((now or datetime.now(timezone.utc)) - when).total_seconds() / 60


def status_label(status: str) -> str:
    return STATUS_LABELS.get((status or "").lower(), (status or "unknown").replace("_", " "))


# ---- what the live meeting page and the lobby alert say, per notetaker state -------------------------------------
LOBBIES = {"teams": "the Teams lobby (look under Suspected threats)", "google_meet": "the Google Meet waiting list",
           "zoom": "the Zoom waiting room"}
LOBBY_WAIT_MIN = 15                # the engine gives up on a notetaker nobody admits after this long
LIVE_BANNERS = {
    "requested": "{bot} is on its way to the meeting.",
    "joining": "{bot} is joining the meeting.",
    "awaiting_admission": "{bot} is waiting to be let in. Admit it from {lobby}; it leaves in {wait} minutes.",
    "needs_help": "{bot} needs help to get in. Admit it from {lobby}, or check the meeting's guest settings.",
    "needs_human_help": "{bot} needs help to get in. Admit it from {lobby}, or check the meeting's guest settings.",
    "active": "{bot} is recording.",
    "stopping": "{bot} is leaving the meeting.",
}
WARN_STATES = frozenset({"awaiting_admission", "needs_help", "needs_human_help"})


def lobby_of(platform: str | None) -> str:
    """Where people admit a waiting notetaker on this meeting's platform."""
    return LOBBIES.get((platform or "").lower(), "the meeting's lobby")


def live_banner(status: str, platform: str | None, bot_name: str) -> dict:
    """The live banner's sentence for a notetaker state, and whether it needs the rep (lobby, needs help)."""
    state = (status or "").lower()
    template = LIVE_BANNERS.get(state, "{bot} is in the meeting.")
    return {"text": template.format(bot=bot_name, lobby=lobby_of(platform), wait=LOBBY_WAIT_MIN),
            "warn": state in WARN_STATES}


def lobby_alert(title: str, platform: str | None, bot_name: str) -> str:
    """The bell's line when a notetaker waits in a lobby."""
    return f"{title}: admit {bot_name} from {lobby_of(platform)}; it leaves in {LOBBY_WAIT_MIN} minutes."


def help_alert(title: str, platform: str | None, bot_name: str) -> str:
    """The bell's line when a notetaker needs help to get in."""
    return (f"{bot_name} needs help to get into {title}. Admit it from {lobby_of(platform)}, or check the "
            "meeting's guest settings.")


def status_tone(status: str) -> str:
    return STATUS_TONES.get((status or "").lower(), "")


PLATFORM_REFUSED = {
    "google_meet": "Google Meet wouldn't let the notetaker ask to join. In Meet's Host controls, set Meeting access "
                   "to Open, then send it again",
}


def _platform_refused(row: dict, data: dict) -> str | None:
    """The platform turned the notetaker away before anyone in the meeting saw a request (the engine attributes the
    refusal to the platform): say so, rather than blaming a person who never got asked."""
    evidence = data.get("join_evidence") or {}
    by_platform = evidence.get("attribution") == "exogenous_platform"
    if not by_platform and not str(data.get("reason") or "").startswith("google_meet_join_refused"):
        return None
    platform = row.get("platform") or ""
    return PLATFORM_REFUSED.get(platform, f"{platform_name(platform) or 'The meeting platform'} wouldn't let the "
                                          "notetaker ask to join; check the meeting's guest access settings")


def stop_reason(row: dict) -> str:
    """Why the notetaker left, in plain words ('' when the engine doesn't say)."""
    data = row.get("data") or {}
    reason = str(data.get("completion_reason") or "").lower()
    if reason == "awaiting_admission_rejected":
        refused = _platform_refused(row, data)
        if refused:
            return refused
    if reason:
        return STOP_REASONS.get(reason, reason.replace("_", " ").capitalize())
    if (row.get("status") or "").lower() == "failed":
        stage = str(data.get("failure_stage") or "").replace("_", " ")
        return f"The notetaker failed while {stage}" if stage else "The notetaker failed"
    return ""


def not_recorded(row: dict) -> str | None:
    """The reason this meeting has no recording, or None when it has (or may still get) one."""
    status = (row.get("status") or "").lower()
    reason = str((row.get("data") or {}).get("completion_reason") or "").lower()
    if status == "failed" or reason in NOTHING_RECORDED:
        return stop_reason(row)
    return None


def display_status(row: dict) -> str:
    return "not_recorded" if not_recorded(row) is not None else (row.get("status") or "").lower()


def untitled_label(platform: str | None, when: datetime | None, tz=None) -> str:
    """The name of a meeting that has no title: 'Untitled meeting · Google Meet · 07 Dec'. Never the engine's id."""
    parts = ["Untitled meeting", platform_name(platform), when.astimezone(tz).strftime("%d %b") if when else ""]
    return " · ".join(p for p in parts if p)


def display_title(title: str | None, platform: str | None, when: datetime | None, ai_title: str = "", tz=None) -> str:
    """What to call a meeting wherever a title is shown: the title a person gave it, else the short AI title written
    at analysis time, else "Untitled meeting · Teams · 07 Dec". Never the engine's meeting id."""
    return (title or "").strip() or (ai_title or "").strip() or untitled_label(platform, when, tz)


def stored_title(stored, tz=None) -> str:
    """display_title for a stored analysis (its meeting's title, the analysis's AI title, its start or analysis date)."""
    ref = stored.meeting
    return display_title(ref.title, ref.platform, ref.started_at or stored.analyzed_at, stored.analysis.ai_title, tz)


def row_title(row: dict, ai_titles: dict | None = None, tz=None) -> str:
    """display_title for an engine row. `ai_titles` is Store.ai_titles(...): AI titles by meeting key (the row's id as
    text), for lists that haven't loaded the analyses."""
    ref = meeting_ref(row)
    return display_title(ref.title, ref.platform, ref.started_at or meeting_time(row),
                         (ai_titles or {}).get(str(row.get("id")), ""), tz)


def page_title(row: dict, stored=None, tz=None) -> str:
    """display_title for one meeting's page: its own title, else its stored analysis's AI title."""
    ai_title = stored.analysis.ai_title if stored is not None else ""
    return row_title(row, {str(row.get("id")): ai_title} if ai_title else None, tz)


def ref_title(ref, tz=None) -> str:
    """display_title for a MeetingRef, for pages that have no analysis at hand."""
    return display_title(ref.title, ref.platform, ref.started_at, tz=tz)


def _same_failed_link(a: dict, b: dict) -> bool:
    key_a, key_b = meeting_key(a), meeting_key(b)
    return key_a is not None and key_a == key_b and a.get("user_id") == b.get("user_id")


def fold_failed(entries: list[dict]) -> list[dict]:
    """Meetings-list entries (newest first) where consecutive runs that recorded nothing for one meeting link
    become a single entry: the newest, plus `tries` (how many runs, counting runs already folded together)
    and `attempts` (every entry, newest first, each keeping its own link). A lone run passes through."""
    out: list[dict] = []
    streak: list[dict] = []

    def close() -> None:
        if len(streak) > 1:
            out.append({**streak[0], "tries": sum(e.get("runs", 1) for e in streak), "attempts": tuple(streak)})
        else:
            out.extend(streak)
        streak.clear()

    for entry in entries:
        if entry.get("status") != "not_recorded":
            close()
            out.append(entry)
        elif streak and not _same_failed_link(streak[0]["row"], entry["row"]):
            close()
            streak.append(entry)
        else:
            streak.append(entry)
    close()
    return out


def _invite_words(row: dict) -> list[str]:
    """Each invited person's name and email, their email's domain, and the company the domain names
    ("northwind-health.example" -> "northwind health")."""
    words: list[str] = []
    for person in (row.get("data") or {}).get("attendees") or []:
        if not isinstance(person, dict):
            continue
        email = str(person.get("email") or "")
        domain = email.rsplit("@", 1)[1] if "@" in email else ""
        words += [str(person.get("name") or ""), email, domain,
                  domain.split(".")[0].replace("-", " ").replace("_", " ")]
    return words


def search_text(row: dict, title: str = "") -> str:
    """What the meetings-list search reads: the title the list shows (a person's, else the AI title), the meeting id
    and platform, and the people on the invite with their companies."""
    ref = meeting_ref(row)
    return " ".join([title, ref.title or "", ref.native_id, ref.platform, platform_name(ref.platform),
                     *_invite_words(row)]).lower()


def matches(row: dict, query: str, platform: str, status: str, shown_status: str | None = None,
            title: str = "") -> bool:
    """The meetings-list filters: free text over `search_text` (every word must appear), plus platform and status."""
    ref = meeting_ref(row)
    if platform and ref.platform.lower() != platform:
        return False
    if status and (shown_status if shown_status is not None else display_status(row)) != status:
        return False
    text = search_text(row, title)
    return all(word in text for word in query.lower().split())


@dataclass(frozen=True)
class Block:
    speaker: str
    colour: int
    label: str                    # mm:ss (or h:mm:ss) into the recording
    seek_s: float                 # where the audio player should jump
    texts: tuple[str, ...] = field(default_factory=tuple)
    starts: tuple[int, ...] = field(default_factory=tuple)     # each line's start (ms): live lines are matched on it


def _clock(seconds: float) -> str:
    whole = max(0, int(seconds))
    hours, rest = divmod(whole, 3600)
    return f"{hours}:{rest // 60:02d}:{rest % 60:02d}" if hours else f"{rest // 60:02d}:{rest % 60:02d}"


def transcript_blocks(lines: list[Line], source: str) -> list[Block]:
    """Consecutive lines from one speaker become one block. Whisper times already count from the start
    of the recording; Teams caption times are clock times, so they count from the first caption."""
    if not lines:
        return []
    origin = 0 if source == "whisper" else lines[0].start_ms
    colours = speaker_colours(lines)
    blocks: list[Block] = []
    last_ms = None
    for line in lines:
        colour = colours[line.speaker]
        seconds = max(0, line.start_ms - origin) / 1000
        if blocks and blocks[-1].speaker == line.speaker and last_ms is not None and line.start_ms - last_ms <= GROUP_GAP_MS:
            blocks[-1] = Block(blocks[-1].speaker, blocks[-1].colour, blocks[-1].label, blocks[-1].seek_s,
                               (*blocks[-1].texts, line.text), (*blocks[-1].starts, line.start_ms))
        else:
            blocks.append(Block(line.speaker, colour, _clock(seconds), seconds, (line.text,), (line.start_ms,)))
        last_ms = line.start_ms
    return blocks


def facts(row: dict, lines: list[Line]) -> dict:
    """The meeting-info panel."""
    ref = meeting_ref(row)
    shown = display_status(row)
    return {"platform": platform_name(ref.platform), "when": ref.started_at, "duration": duration(ref.started_at, ref.ended_at),
            "status": status_label(shown), "tone": status_tone(shown), "reason": stop_reason(row),
            "speakers": len({line.speaker for line in lines}),
            "words": sum(len(line.text.split()) for line in lines)}


# ---- the AI notes: the strip at the top, what each recommended action links to, suggested questions -----------
UNSTATED = {"", "not stated", "unknown", "n/a", "na", "none", "—", "-", "tbd", "not mentioned", "not discussed"}
MEDDICC_FIELDS = ("metrics", "economic_buyer", "decision_criteria", "decision_process", "identify_pain", "champion",
                  "competition")
OUTCOME_MAX = 160
QUESTIONS = 3
GENERIC_QUESTIONS = ("What did they say about budget, timeline and who decides?",
                     "What objections or concerns did they raise?",
                     "Summarise this meeting in three bullets for a colleague who missed it.")


def _clip(text: str, limit: int) -> str:
    text = " ".join(str(text or "").split())
    return text if len(text) <= limit else text[: limit - 1].rstrip() + "…"


def _first_sentence(text: str) -> str:
    text = " ".join(str(text or "").split())
    stop = next((i for i, ch in enumerate(text) if ch in ".!?" and (i + 1 == len(text) or text[i + 1] == " ")), None)
    return text if stop is None else text[: stop + 1]


def _meddicc_coverage(a) -> dict:
    filled = sum(1 for name in MEDDICC_FIELDS if str(getattr(a.meddicc, name, "") or "").strip().lower() not in UNSTATED)
    total = len(MEDDICC_FIELDS)
    return {"filled": filled, "total": total, "text": f"{filled} of {total}", "percent": round(100 * filled / total)}


def _next_step(a) -> dict | None:
    if a.action_items:
        item = a.action_items[0]
        return {"task": item.task, "owner": item.owner, "due": item.due}
    return {"task": a.next_steps[0], "owner": "", "due": ""} if a.next_steps else None


def _biggest_risk(a) -> dict | None:
    if not a.risk_flags:
        return None
    risk = next((r for r in a.risk_flags if r.impact.strip()), a.risk_flags[0])
    return {"flag": risk.flag, "impact": risk.impact}


def glance(a) -> dict:
    """The At a glance strip, from fields the analysis already has: the outcome in one line (the first decision,
    else the summary's first sentence), lead score, sentiment, MEDDICC coverage, the next step and who owns it,
    and the biggest risk (the first one that says what it would cost, else the first)."""
    outcome = a.decisions[0] if a.decisions else _first_sentence(a.summary)
    return {"outcome": _clip(outcome, OUTCOME_MAX), "lead_score": a.lead_score.score,
            "sentiment": {"label": (a.sentiment.overall or "").strip().capitalize(), "score": a.sentiment.score},
            "meddicc": _meddicc_coverage(a), "next_step": _next_step(a), "risk": _biggest_risk(a)}


def recommended_actions(a, meeting_id: int, can_act: bool) -> list[dict]:
    """Each recommended action in plain words, with a link only where something real exists: the customer
    follow-up draft ("Draft follow-up") for Send email, this page's HubSpot section for Update CRM and Plan a
    meeting for the two meeting actions. The email and HubSpot pages are for people who can act on the meeting."""
    targets = {"SEND_EMAIL": f"/emails/customer/{meeting_id}" if can_act else "",
               "UPDATE_CRM": "#sec-hubspot" if can_act else "",
               "SET_UP_MEETING": "/plan", "FOLLOW_UP_CALL": "/plan"}
    labels = {"SEND_EMAIL": "Draft follow-up"}
    return [{"text": r.action, "label": labels.get(r.type) or action_label(r.type), "href": targets.get(r.type, "")}
            for r in a.recommended_actions]


def suggested_questions(a) -> list[str]:
    """Three questions worth asking Dialo about this meeting: from its open risks, the customer's questions and its
    next steps, topped up with general ones so there are always three."""
    found: list[str] = []
    risk = _biggest_risk(a)
    if risk:
        found.append(f"What exactly did they say about “{_clip(risk['flag'], 90)}”, and what would settle it?")
    asked = next((q for q in a.questions_asked if not q.by_seller), None)
    if asked:
        found.append(f"Did we answer {asked.speaker}'s question: “{_clip(asked.question, 120)}”")
    step = a.next_steps[0] if a.next_steps else (a.action_items[0].task if a.action_items else "")
    if step:
        found.append(f"What do we still need to do for “{_clip(step, 100)}”, and who owns it?")
    for general in GENERIC_QUESTIONS:
        if len(found) >= QUESTIONS:
            break
        found.append(general)
    return found[:QUESTIONS]
