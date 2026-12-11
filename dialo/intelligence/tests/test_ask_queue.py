"""Dialo AI questions wait their turn instead of being refused: a few are answered at once, the rest queue in order."""
import threading
import time
from html import unescape

import pytest

from dialo_intel.ask_queue import ASK_BUSY, AT_ONCE_API, AT_ONCE_CLI, AskQueue, capacity_for
from dialo_intel.web_meeting_tools import ASK_GATE
from tests import test_week_story as story
from tests.fakes import ORIGIN, ROW, World
from tests.test_ask_meetings import Llm, cite

ADMIN = "admin@example.test"


def eventually(check, seconds=5.0):
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if check():
            return True
        time.sleep(0.02)
    return False


def hold(queue: AskQueue, user_id: int, started_first: bool = True):
    """A question for `user_id` that, once its turn comes, holds its slot until the returned event is set."""
    started, release = threading.Event(), threading.Event()

    def run():
        with queue.turn(user_id):
            started.set()
            release.wait(5)

    threading.Thread(target=run, daemon=True).start()
    assert started.wait(5) if started_first else eventually(lambda: queue.place(user_id) is not None)
    return release


# ---- the queue ---------------------------------------------------------------------------------------------------
def test_a_third_question_waits_for_a_free_slot_instead_of_being_refused():
    queue = AskQueue(at_once=2)
    first, second = hold(queue, 1), hold(queue, 2)
    answered = threading.Event()

    def third():
        with queue.turn(3):
            answered.set()

    threading.Thread(target=third, daemon=True).start()
    assert eventually(lambda: queue.place(3) == (False, 0))          # waiting, nobody else ahead in the line
    assert not answered.is_set()
    first.set()
    assert answered.wait(5)
    second.set()


def test_the_line_is_first_come_first_served_and_each_person_sees_their_place():
    queue = AskQueue(at_once=1)
    releases = [hold(queue, 1), hold(queue, 2, started_first=False), hold(queue, 3, started_first=False)]
    assert queue.place(1) == (True, 0) and queue.place(2) == (False, 0) and queue.place(3) == (False, 1)
    assert queue.place(4) is None
    releases[0].set()
    assert eventually(lambda: queue.place(2) == (True, 0)) and queue.place(3) == (False, 0)
    for release in releases:
        release.set()


def test_one_question_per_person_and_a_full_line_are_refused_at_once():
    queue = AskQueue(at_once=1, max_waiting=1)
    release = hold(queue, 1)
    with pytest.raises(RuntimeError, match="other questions"):
        with queue.turn(1):
            pass
    waiting = threading.Thread(target=lambda: queue.turn(2).__enter__(), daemon=True)
    waiting.start()
    assert eventually(lambda: queue.place(2) == (False, 0))
    with pytest.raises(RuntimeError) as full:
        with queue.turn(3):
            pass
    assert str(full.value) == ASK_BUSY
    release.set()


def test_a_question_that_waits_too_long_gives_up_and_leaves_the_line():
    queue = AskQueue(at_once=1, max_wait_s=0.1)
    release = hold(queue, 1)
    with pytest.raises(RuntimeError, match="other questions"):
        with queue.turn(2):
            pass
    assert queue.place(2) is None
    release.set()


def test_work_that_need_not_wait_takes_a_free_slot_or_none_at_all():
    queue = AskQueue(at_once=1)
    with queue.turn(1, wait_s=0):                                   # a free slot: taken at once
        assert queue.place(1) == (True, 0)
    release = hold(queue, 2)
    started = time.monotonic()
    with pytest.raises(RuntimeError, match="other questions"):
        with queue.turn(3, wait_s=0):
            pass
    assert time.monotonic() - started < 1 and queue.place(3) is None
    release.set()


def test_work_runs_in_the_background_in_turn():
    queue = AskQueue(at_once=1)
    release = hold(queue, 1)
    ticket, future = queue.submit(2, lambda: "answered", kind="ask", label="Budget?")
    assert ticket.label == "Budget?" and queue.place(2) == (False, 0) and not future.done()
    release.set()
    assert future.result(5) == "answered" and eventually(lambda: queue.place(2) is None)


def test_a_failed_background_answer_frees_its_slot():
    queue = AskQueue(at_once=1)
    _ticket, future = queue.submit(2, lambda: 1 / 0)
    with pytest.raises(ZeroDivisionError):
        future.result(5)
    assert eventually(lambda: queue.place(2) is None)
    with queue.turn(3):
        pass


def test_the_api_back_end_answers_more_at_once_than_the_cli():
    class Service:
        model_name = "claude-api"
    assert capacity_for(Service()) == AT_ONCE_API > AT_ONCE_CLI
    Service.model_name = "claude-cli:sonnet"
    assert capacity_for(Service()) == AT_ONCE_CLI


# ---- Quick ask: answered in the background, the page shows the person's place ---------------------------------------
@pytest.fixture
def world(tmp_path):
    w = World(tmp_path)
    w.operator_engine.rows = [{**ROW, "data": {"title": "Acme intro"}}]
    w.service.analyze(w.operator_engine, 6)
    return w


def test_a_third_concurrent_quick_ask_is_queued_not_refused(world):
    admin = world.client(ADMIN)
    world.service.ask_llm = Llm("Budget is open.", [cite("meeting 1", "Acme Health wants faster provider credentialing.")])
    first, second = hold(ASK_GATE, 9001), hold(ASK_GATE, 9002)       # two other people's questions take both slots
    try:
        page = admin.post("/ask", data={"question": "What about budget?"}, headers=ORIGIN)
        text = unescape(page.text)
        assert page.status_code == 200 and "Dialo AI couldn't answer" not in text and ASK_BUSY not in text
        assert "What about budget?" in text and "data-ask-pending" in text and "You're next" in text
        place = admin.get("/ask/pending").json()
        assert (place["pending"], place["running"], place["ahead"]) == (True, False, 0) and "next" in place["status"]
    finally:
        first.set()
        second.set()
    assert eventually(lambda: admin.get("/ask/pending").json()["pending"] is False)
    done = admin.get("/ask").text
    assert "Budget is open." in done and "data-ask-pending" not in done


def test_a_quick_ask_answered_at_once_shows_the_answer_straight_away(world):
    admin = world.client(ADMIN)
    world.service.ask_llm = Llm("Budget is open.", [])
    page = admin.post("/ask", data={"question": "Budget?"}, headers=ORIGIN).text
    assert "Budget is open." in page and "data-ask-pending" not in page


def test_a_person_with_a_question_in_line_is_told_to_wait_for_it(world):
    admin = world.client(ADMIN)
    user = world.accounts.users.by_email(ADMIN)
    world.service.ask_llm = Llm("Never asked.", [])
    with ASK_GATE.turn(user.id):
        page = admin.post("/ask", data={"question": "Again?"}, headers=ORIGIN).text
    assert "still answering your last question" in page and world.service.ask_llm.calls == []


def test_a_background_failure_is_shown_once(world):
    admin = world.client(ADMIN)

    class Broken:
        def complete_json(self, **kwargs):
            raise RuntimeError("Claude CLI failed: boom")
    world.service.ask_llm = Broken()
    page = unescape(admin.post("/ask", data={"question": "Budget?"}, headers=ORIGIN).text)
    assert "Dialo AI couldn't answer" in page and "boom" not in page
    assert "Dialo AI couldn't answer" not in unescape(admin.get("/ask").text)


def test_the_week_story_never_waits_behind_peoples_questions(tmp_path, monkeypatch):
    rows, stored = story.scenario()
    w = World(tmp_path, rows=rows)
    w.client(story.ADMIN)
    w.service.store.remember_meetings(rows)
    for s in stored:
        w.service.store.save(s)
    w.service.ask_llm = story.StoryLlm(["Never written."])
    monkeypatch.setattr(ASK_GATE, "_max_wait_s", 3.0)
    first, second = hold(ASK_GATE, 9001), hold(ASK_GATE, 9002)       # Claude is busy with other people's questions
    try:
        started = time.monotonic()
        card = story.card_of(w.client(story.ADMIN).get("/week-story?scope=team").text)
        assert time.monotonic() - started < 2                          # the templated story, without waiting
    finally:
        first.set()
        second.set()
    assert "The team held 2 meetings" in card and w.service.ask_llm.calls == []


def test_the_queue_place_is_there_for_every_page_that_asks(world):
    admin = world.client(ADMIN)
    assert admin.get("/ai/queue").json() == {"waiting": False, "running": False, "ahead": 0, "status": ""}
    user = world.accounts.users.by_email(ADMIN)
    first, second = hold(ASK_GATE, 9001), hold(ASK_GATE, 9002)
    mine = hold(ASK_GATE, user.id, started_first=False)           # the meeting page's question, waiting its turn
    try:
        place = admin.get("/ai/queue").json()
        assert (place["waiting"], place["running"]) == (True, False) and "You're next" in place["status"]
    finally:
        for release in (first, second, mine):
            release.set()
    assert eventually(lambda: ASK_GATE.place(user.id) is None)
