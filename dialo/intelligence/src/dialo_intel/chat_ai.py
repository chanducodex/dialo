"""Chat turns: the conversation so far, the question, and the material Dialo may answer from.

The material is the meeting reports and transcript moments that best match the question among the meetings the
person may see (or one account's meetings), or the context the chat is pinned to (one meeting's transcript and
report, or a workspace file), plus any text files attached to the chat. Claude answers only from that material;
quotes it gives are checked word for word, and the conversation itself is never treated as a source.
"""
from __future__ import annotations

import json
from dataclasses import dataclass

from dialo_intel.ask import SYSTEM, Answer, answer_schema, citation_number, verified
from dialo_intel.llm import JsonModel
from dialo_intel.models import Line, MeetingRef, StoredAnalysis
from dialo_intel.transcript import render_for_prompt

HISTORY_CHARS = 12_000            # about 3k tokens of earlier turns, newest kept
MATERIAL_CHARS = 280_000
MAX_REPORTS = 40
MAX_ATTACHMENT_BYTES = 200_000
ATTACHMENT_TYPES = (".txt", ".md", ".csv")
CHAT_PROMPT = ("Answer the QUESTION at the top of standard input as the next turn of the CONVERSATION, using only "
               "the MATERIAL below it. The conversation is context for what the person means, never a source. "
               "In 'where', name the source: 'meeting 3', 'moment 2', a [mm:ss] timestamp, 'file', or "
               "'attachment: <name>'.")
SUGGESTIONS = {
    "meeting": ("Recap this meeting in five bullets", "What was decided, and who owns each next step?",
                "Draft a follow-up email to the customer"),
    "account": ("What are the biggest risks on this deal?", "What's the next best action, and why?",
                "Who are the stakeholders, and where does each stand?"),
    "file": ("Summarise this file", "What's missing or out of date here?", "Turn this into a short brief"),
    "": ("Which deals need my attention, and why?", "What did customers ask about pricing recently?",
         "List the follow-ups I owe, by meeting"),
}


@dataclass(frozen=True)
class Material:
    label: str                    # what the answer is grounded in, for the page
    text: str                     # the material Claude reads (and quotes are checked against)
    links: dict                   # 'meeting N' number -> meeting id


@dataclass(frozen=True)
class Turn:
    role: str
    content: str


def _report(number: int, stored: StoredAnalysis) -> dict:
    a, m = stored.analysis, stored.meeting
    return {"meeting": number, "title": m.title or m.native_id,
            "date": m.started_at.date().isoformat() if m.started_at else None, "type": a.meeting_type,
            "summary": a.summary, "key_points": a.key_points, "decisions": a.decisions, "next_steps": a.next_steps,
            "action_items": [f"{i.task} ({i.owner}{', due ' + i.due if i.due else ''})" for i in a.action_items],
            "risks": [f'{r.flag}: "{r.quote}"' for r in a.risk_flags],
            "buying_signals": [f'{s.signal}: "{s.quote}"' for s in a.buying_signals],
            "lead_score": a.lead_score.score, "sentiment": a.sentiment.overall}


def reports_material(analyses: list[StoredAnalysis], label: str) -> Material:
    chosen = analyses[:MAX_REPORTS]
    text = json.dumps([_report(n, s) for n, s in enumerate(chosen, start=1)], ensure_ascii=False)
    links = {str(n): s.meeting.meeting_id for n, s in enumerate(chosen, start=1) if s.meeting.meeting_id is not None}
    return Material(label=label, text=f"MEETING REPORTS:\n{text}", links=links)


def found_material(reports: list[StoredAnalysis], moments, label: str) -> Material:
    """The reports and transcript moments retrieved for a question (ask_retrieval): reports are 'meeting N' and
    moments 'moment N', and each links to its meeting."""
    material = reports_material(reports, label)
    if not moments:
        return material
    said = json.dumps([{"moment": m.number, "meeting": m.title, "at": m.clock, "speaker": m.speaker, "said": m.text}
                       for m in moments], ensure_ascii=False)
    return Material(label, f"{material.text}\n\nTRANSCRIPT MOMENTS (lines said in meetings, matching the question):\n"
                           f"{said}", {**material.links, **{f"moment {m.number}": m.meeting_id for m in moments}})


def link_key(where: str) -> str:
    """The Material.links key a citation names: 'moment 2' for a transcript moment, else the meeting number."""
    number = citation_number(where)
    return f"moment {int(number)}" if number and "moment" in (where or "").lower() else number


def meeting_material(ref: MeetingRef, lines: list[Line], stored: StoredAnalysis | None) -> Material:
    transcript = render_for_prompt(lines)
    if len(transcript) > MATERIAL_CHARS:
        half = MATERIAL_CHARS // 2
        transcript = transcript[:half] + "\n[... middle of the meeting left out ...]\n" + transcript[-half:]
    report = json.dumps(_report(1, stored), ensure_ascii=False) if stored is not None else "(not analysed yet)"
    links = {"1": ref.meeting_id} if ref.meeting_id is not None else {}
    return Material(label=f"Meeting: {ref.title or ref.native_id}", links=links,
                    text=f"MEETING 1: {ref.title or ref.native_id}\nREPORT:\n{report}\n"
                         f"TRANSCRIPT ([mm:ss] Speaker: words):\n{transcript}")


def file_material(path: str, text: str) -> Material:
    return Material(label=f"Workspace file: {path}", text=f"FILE {path}:\n{text[:MATERIAL_CHARS]}", links={})


def with_attachments(material: Material, attachments: list[tuple[str, str]]) -> Material:
    if not attachments:
        return material
    extra = "\n\n".join(f"ATTACHMENT {name}:\n{content}" for name, content in attachments)
    return Material(material.label, f"{material.text}\n\n{extra}", material.links)


def trimmed_history(turns: list[Turn], budget: int = HISTORY_CHARS) -> list[Turn]:
    """The newest earlier turns that fit the budget, oldest first."""
    kept, used = [], 0
    for turn in reversed(turns):
        cost = len(turn.content) + 12
        if used + cost > budget:
            break
        kept, used = [turn, *kept], used + cost
    return kept


def clean_attachment(name: str, data: bytes) -> tuple[str, str] | None:
    """A small UTF-8 text file (.txt, .md, .csv) as (name, text), else None. Never executed or rendered as HTML."""
    base = (name or "").replace("\\", "/").rsplit("/", 1)[-1].strip()[:120]
    if not base.lower().endswith(ATTACHMENT_TYPES) or not data or len(data) > MAX_ATTACHMENT_BYTES:
        return None
    try:
        text = data.decode("utf-8-sig")
    except UnicodeDecodeError:
        return None
    return (base, text) if "\x00" not in text else None


def _stdin(question: str, history: list[Turn], material: Material) -> str:
    said = "\n".join(f"{'Person' if t.role == 'user' else 'Dialo'}: {t.content}" for t in history) or "(new chat)"
    return f"QUESTION:\n{question}\n\nCONVERSATION SO FAR:\n{said}\n\nMATERIAL ({material.label}):\n{material.text}"


def answer_turn(llm: JsonModel, question: str, history: list[Turn], material: Material) -> tuple[Answer, dict]:
    """Claude's answer with only the quotes really in the material, and meeting links by citation."""
    raw = llm.complete_json(system=SYSTEM, prompt=CHAT_PROMPT, schema=answer_schema(),
                            stdin_text=_stdin(question, trimmed_history(history), material))
    answer = verified(Answer.model_validate(raw), material.text)
    links = {c.where: material.links.get(link_key(c.where)) for c in answer.citations
             if material.links.get(link_key(c.where)) is not None}
    if len(material.links) == 1 and not links:
        only = next(iter(material.links.values()))
        links = {c.where: only for c in answer.citations}
    return answer, links
