"""Workspace polish: engine names never show, markdown reads right, and the person lands on their own workspace."""
import pytest

from dialo_intel.workspace_client import shown_author
from dialo_intel.workspace_view import render_markdown


@pytest.mark.parametrize(("raw", "shown"), [("vexa-agent", "Dialo agent"), ("vexa agent", "Dialo agent"),
                                            ("vexa", "Dialo agent"), ("vexa-platform", "Dialo"),
                                            ("Vexa Platform Bot", "Dialo"), ("Priya Nair", "Priya Nair")])
def test_engine_authors_are_shown_as_dialo(raw, shown):
    assert shown_author(raw) == shown


def test_underscores_make_italics_but_not_inside_names_or_links():
    html = str(render_markdown("_Who this workspace belongs to._ See meeting_ui.md and "
                               "[docs](https://example.com/a_b_c).", []))
    assert "<em>Who this workspace belongs to.</em>" in html
    assert "meeting_ui.md" in html and 'href="https://example.com/a_b_c"' in html


def test_a_quote_over_several_lines_is_one_quote():
    html = str(render_markdown("> New here? The one thing it\n> needs from you is your name.\n>\n> A second paragraph.",
                               []))
    assert html.count("<blockquote>") == 1
    assert "The one thing it needs from you is your name." in html and "A second paragraph." in html


# ---- a file tree people can read -------------------------------------------------------------------
from dialo_intel.workspace_search import search_files                                     # noqa: E402
from dialo_intel.workspace_tree import build_nodes, file_label, folder_label, open_folders  # noqa: E402
from tests.test_workspace import ADMIN, FakeWorkspace, world                              # noqa: E402,F401


@pytest.mark.parametrize(("path", "label"), [("kg/entities/person/jane-liu.md", "Jane Liu"),
                                             ("kg/entities/company/acme-corp.md", "Acme Corp"),
                                             ("kg/entities/meeting/2026-06-12-acme-intro.md", "12 Jun 2026 · Acme intro"),
                                             ("kg/index.md", "Overview"), ("README.md", "README"),
                                             ("agents/meeting-ui.md", "Meeting UI"),
                                             ("agents/meeting.schema.json", "meeting.schema.json")])
def test_files_get_names_people_read(path, label):
    assert file_label(path) == label


def test_known_folders_get_names_people_read():
    assert (folder_label("kg"), folder_label("person"), folder_label("company")) == ("Knowledge", "People", "Companies")
    assert folder_label("customer-notes") == "Customer notes"


def test_the_tree_nests_folders_first_with_counts_and_newest_meetings_first():
    nodes = build_nodes(["README.md", "kg/index.md", "kg/entities/person/jane-liu.md", "kg/entities/company/acme-corp.md",
                         "kg/entities/meeting/2026-05-01-kickoff.md", "kg/entities/meeting/2026-06-12-acme-intro.md"])
    assert [n.label for n in nodes] == ["Knowledge", "README"]
    knowledge = nodes[0]
    assert knowledge.folder and knowledge.count == 5
    assert [c.label for c in knowledge.children] == ["Entities", "Overview"]
    entities = knowledge.children[0]
    assert [c.label for c in entities.children] == ["Companies", "Meetings", "People"]
    assert [c.label for c in entities.children[1].children] == ["12 Jun 2026 · Acme intro", "1 May 2026 · Kickoff"]


def test_the_folders_around_the_open_file_start_open():
    many = [f"kg/entities/person/p{i}.md" for i in range(20)] + ["agents/README.md"]
    assert open_folders("kg/entities/person/p3.md", many) == {"kg", "kg/entities", "kg/entities/person"}
    assert open_folders(None, ["a/b/c.md", "d/e.md"]) == {"a", "a/b", "d"}      # a small workspace starts open


# ---- search looks inside notes, safely ---------------------------------------------------------------
NOTES = {"README.md": "# Read me\nNothing here.",
         "kg/entities/person/jane-liu.md": "# Jane Liu\nChampion at Acme. Prefers <b>email</b> over calls.",
         "img/logo.png": "Acme email"}


def _read(path, slug):
    return NOTES[path]


def test_search_finds_words_inside_notes_with_a_safe_snippet():
    found = search_files("acme email", {"": list(NOTES)}, _read, {"": "Personal"})
    assert [h["path"] for h in found.hits] == ["kg/entities/person/jane-liu.md"]
    snippet = str(found.hits[0]["snippet"])
    assert "<mark>email</mark>" in snippet and "<mark>Acme</mark>" in snippet
    assert "&lt;b&gt;" in snippet and "<b>" not in snippet
    assert found.complete and found.hits[0]["title"] == "Jane Liu"


def test_name_matches_come_first_and_only_once():
    found = search_files("jane", {"": list(NOTES)}, _read, {"": "Personal"})
    assert [(h["path"], h["where"]) for h in found.hits] == [("kg/entities/person/jane-liu.md", "name")]


def test_search_stops_at_its_time_budget():
    ticks = iter(range(100))
    files = {"": [f"n{i}.md" for i in range(30)]}
    found = search_files("zzz", files, lambda path, slug: "nothing", {"": "Personal"}, budget_s=5,
                         clock=lambda: next(ticks))
    assert not found.complete and found.scanned < 30


# ---- the page ----------------------------------------------------------------------------------------
class TwoWorkspaces(FakeWorkspace):
    def active(self):
        return [{"slug": "", "name": "Personal", "primary": True}, {"slug": "deal-room-b6628f", "name": "deal-room-b6628f"}]

    def tree(self, slug=None, hidden=False):
        return list(self.files) if slug else []

    def git(self, slug=None):
        return super().git(slug) if slug else {"branch": "", "changes": [], "commits": []}


def test_an_empty_personal_workspace_opens_the_one_with_notes(world):
    world.workspace = TwoWorkspaces()
    browser = world.client(ADMIN)
    landed = browser.get("/workspace", follow_redirects=False)
    assert landed.status_code == 303 and "slug=deal-room-b6628f" in landed.headers["location"]
    own = browser.get("/workspace?personal=1")
    assert own.status_code == 200 and "Create my workspace" in own.text


def test_the_file_tree_reads_like_a_notebook(world):
    page = world.client(ADMIN).get("/workspace?f=kg/entities/company/acme-corp.md").text
    assert ">Acme Corp<" in page and ">Companies<" in page and "<details" in page
    assert 'title="kg/entities/company/acme-corp.md"' in page and 'aria-current="page"' in page


def test_searching_looks_inside_notes(world):
    page = world.client(ADMIN).get("/workspace?q=champion").text
    assert "acme-corp.md" in page and "<mark>Champion</mark>" in page


def test_italics_can_hold_code_and_code_keeps_its_underscores():
    html = str(render_markdown("_Your profile lives in `kg/entities/person/`; the agent fills it._ Run `_not_italic_`.",
                               []))
    assert "<em>Your profile lives in <code>kg/entities/person/</code>; the agent fills it.</em>" in html
    assert "<code>_not_italic_</code>" in html and "\x00" not in html
