"""Who is who in a meeting: matching names, telling the customer's people from colleagues, and reading
how they sounded (the model sometimes writes sentiment as free text). Pure: no I/O."""
from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import datetime

from dialo_intel.models import StoredAnalysis

MOOD_SCORE = {"positive": 100, "neutral": 50, "negative": 0}
UPBEAT = ("positive", "enthusiastic", "supportive", "impressed", "excited", "keen", "happy", "optimistic",
          "interested", "engaged", "warm", "eager", "pleased", "receptive")
WARY = ("negative", "skeptical", "sceptical", "frustrated", "concerned", "unhappy", "resistant", "hostile",
        "worried", "doubtful", "annoyed", "disappointed", "dismissive", "cold")
NEGATORS = frozenset({"not", "no", "never", "isnt", "wasnt", "dont", "doesnt", "didnt", "arent", "werent"})
NEGATION_REACH = 2                 # a negator up to this many words before a cue word turns it round
CLAUSE = re.compile(r"[,;:.!?()]|\bbut\b|\bhowever\b|\bthough\b")
LABEL_END = re.compile(r"[(\[|,/]|\s[-–]\s")   # where the name in a speaker label ends: "Ben Smith (Globex CFO)"


@dataclass(frozen=True)
class MeetingMood:
    """How the customer's people sounded in one meeting (colleagues' voices left out)."""
    meeting_id: int | None
    title: str
    when: datetime
    score: int                   # 0 negative, 50 neutral, 100 positive (average of the prospects)
    labels: tuple[str, ...]

    @property
    def label(self) -> str:
        return "positive" if self.score >= 67 else "negative" if self.score <= 33 else "neutral"


@dataclass(frozen=True)
class ProspectMood:
    positive: int                # % of prospect responses across the account's meetings
    neutral: int
    negative: int
    total: int
    by_meeting: tuple[MeetingMood, ...]      # oldest first, meetings where a prospect spoke

    @property
    def dropped(self) -> bool:
        return len(self.by_meeting) > 1 and self.by_meeting[-1].score < self.by_meeting[-2].score

    @property
    def latest(self) -> str:
        return self.by_meeting[-1].label if self.by_meeting else ""



def mentions(text: str, name: str) -> bool:
    """The person's full name, or their first name as a whole word (3+ letters), appears in the text."""
    lowered = (text or "").lower()
    full = " ".join((name or "").lower().split())
    if not full:
        return False
    if full in lowered:
        return True
    first = full.split()[0]
    return len(first) >= 3 and re.search(rf"\b{re.escape(first)}\b", lowered) is not None



def _words(text: str) -> list[str]:
    """Lower-case words in any script, apostrophes dropped: "isn't" is isnt, "O'Brien" is obrien."""
    return re.findall(r"[^\W_]+", re.sub(r"['’]", "", (text or "").lower()))


def _vote(words: list[str], at: int) -> int:
    """+1 for an upbeat cue word, -1 for a wary one, the other way round after a negator, 0 for any other word.
    Cue words count from the word's start, so 'unhappy' or 'disengaged' don't read as upbeat."""
    word = words[at]
    cue = 1 if word.startswith(UPBEAT) else -1 if word.startswith(WARY) else 0
    negated = any(w in NEGATORS for w in words[max(0, at - NEGATION_REACH):at])
    return -cue if negated else cue


def mood(label: str) -> str:
    """positive / neutral / negative from a sentiment label, which the model sometimes writes as free text.
    'not interested' and 'Not happy with pricing' are negative: not, no, never, isn't, wasn't or don't up to two
    words before a cue word, in the same clause, turn it round."""
    votes = [_vote(words, at) for clause in CLAUSE.split((label or "").lower())
             for words in [_words(clause)] for at in range(len(words))]
    up, down = votes.count(1), votes.count(-1)
    return "positive" if up > down else "negative" if down > up else "neutral"


def first_name(person: str) -> str:
    """'ben' for 'Ben Smith' or for ben.smith@globex.test."""
    words = _words((person or "").split("@")[0])
    return words[0] if words else ""


def _within(words: list[str], name: list[str]) -> bool:
    return any(words[at:at + len(name)] == name for at in range(len(words) - len(name) + 1))


def _initialled(own: list[str], name: list[str]) -> bool:
    """'Asha R' for Asha Rao: the first name, then the initials of the others."""
    return (len(own) == len(name) and own[0] == name[0]
            and all(len(w) == 1 and n.startswith(w) for w, n in zip(own[1:], name[1:])))


def _is_named(label: list[str], own: list[str], name: list[str], taken: frozenset[str]) -> bool:
    """Whether a speaker label (all its words, and those of the name it starts with) is this colleague."""
    if len(name) > 1 and (_within(label, name) or _initialled(own, name)):
        return True
    if not name or own != name[:1]:
        return False                   # someone else's full name ("Ben Smith" isn't Ben Kumar), or no name at all
    return label == own or name[0] not in taken


def is_colleague(speaker: str, colleagues, guests=()) -> bool:
    """A colleague's voice: the label carries their full name ('Ben Kumar (Atlas)', or 'Ben K'). Their first name
    alone ('Ben', 'Ben (host)') counts only when the label is nothing but that name, or when no customer guest on the
    invite shares it; 'Ben Smith (Globex CFO)' is never Ben Kumar. `guests` are those guests' names and emails."""
    label = _words(speaker)
    own = _words(LABEL_END.split(speaker or "", maxsplit=1)[0])
    taken = frozenset(first_name(g) for g in guests) - {""}
    return bool(label) and any(_is_named(label, own, _words(c), taken) for c in colleagues if c)


def prospect_labels(stored: StoredAnalysis, colleagues, guests=()) -> tuple[str, ...]:
    """The customer-side speakers' sentiment in one meeting: everyone who isn't a colleague. `guests` are the
    invite's customer guests (names and emails), who may share a colleague's first name."""
    return tuple(mood(s.label) for s in stored.analysis.sentiment.per_speaker
                 if s.speaker.strip() and not is_colleague(s.speaker, colleagues, guests))


def score_of(labels) -> int:
    """0–100 from positive / neutral / negative labels (their average)."""
    return round(sum(MOOD_SCORE[label] for label in labels) / len(labels))
