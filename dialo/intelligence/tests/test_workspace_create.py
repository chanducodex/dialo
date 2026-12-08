"""New files and folders in a workspace, the way an editor makes them: from the toolbar, or by right-clicking a folder."""
from datetime import date

import pytest

from dialo_intel import web_workspace
from dialo_intel.workspace_client import WorkspaceError
from dialo_intel.workspace_create import new_file, new_folder
from dialo_intel.workspace_tree import folder_choices
from tests.fakes import ORIGIN
from tests.test_workspace import ADMIN, FakeWorkspace, world  # noqa: F401

TODAY = date(2026, 12, 8)


@pytest.mark.parametrize(("folder", "name", "path"), [
    ("kg/entities/person", "Jane Doe", "kg/entities/person/jane-doe.md"),
    ("", "README", "README.md"),
    ("notes", "q3-plan.txt", "notes/q3-plan.txt"),
    ("notes", "deals/Big Deal", "notes/deals/big-deal.md"),
    ("notes", "v1.2 plan", "notes/v1.2-plan.md"),
])
def test_a_typed_name_becomes_a_file_name(folder, name, path):
    assert new_file(folder, name, "", TODAY).path == path


@pytest.mark.parametrize(("folder", "name"), [("", ""), ("", "   "), ("", "../x"), ("", ".hidden"), ("", "a//b"),
                                              ("", "script.py"), ("../up", "x"), ("", "x" * 400), ("", "bad<name>")])
def test_unsafe_or_unsupported_names_are_refused_with_a_reason(folder, name):
    made = new_file(folder, name, "", TODAY)
    assert isinstance(made, str) and made


def test_a_new_note_starts_with_its_title_and_the_details_its_folder_needs():
    person = new_file("kg/entities/person", "Jane Doe", "", TODAY)
    assert person.content.startswith("---\ntype: person\nname: Jane Doe\n---\n# Jane Doe\n")
    meeting = new_file("kg/entities/meeting", "2026-12-08 acme demo", "", TODAY)
    assert "type: meeting\ndate: 2026-12-08\n" in meeting.content
    plain = new_file("notes", "Launch plan", "", TODAY)
    assert plain.content == "# Launch plan\n\n"
    typed = new_file("notes", "Launch plan", "My own words", TODAY)
    assert typed.content == "My own words\n"


def test_text_that_is_too_big_is_refused():
    assert isinstance(new_file("notes", "big", "x" * 1_000_001, TODAY), str)


def test_a_new_folder_is_made_with_an_overview_note_in_it():
    made = new_folder("kg/entities", "Prospects", TODAY)
    assert made.path == "kg/entities/prospects/index.md" and made.content == "# Prospects\n\n"
    assert isinstance(new_folder("", "../x", TODAY), str)


def test_the_folder_picker_lists_every_folder_by_name():
    choices = folder_choices(["README.md", "kg/index.md", "kg/entities/person/jane.md"])
    assert choices == [("kg", "Knowledge"), ("kg/entities", "Knowledge › Entities"),
                       ("kg/entities/person", "Knowledge › Entities › People")]


# ---- the page -------------------------------------------------------------------------------------
class Writable(FakeWorkspace):
    def __init__(self, refuse=None):
        super().__init__()
        self.refuse, self.written = refuse, []

    def create_file(self, path, content, slug=None, create_only=True):
        if self.refuse:
            raise WorkspaceError(*self.refuse)
        self.written.append((path, content, slug))
        self.files.append(path)
        return {"path": path, "sha": "abc1234", "created": True}


def test_creating_a_file_opens_it(world):
    world.workspace = Writable()
    done = world.client(ADMIN).post("/workspace/files/new", headers=ORIGIN, follow_redirects=False,
                                    data={"kind": "file", "folder": "kg/entities/person", "name": "Jane Doe", "content": ""})
    assert done.status_code == 303
    assert "f=kg%2Fentities%2Fperson%2Fjane-doe.md" in done.headers["location"]
    path, content, slug = world.workspace.written[0]
    assert path == "kg/entities/person/jane-doe.md" and content.startswith("---\ntype: person") and slug is None


def test_creating_a_folder_makes_its_overview(world):
    world.workspace = Writable()
    world.client(ADMIN).post("/workspace/files/new", headers=ORIGIN, data={"kind": "folder", "folder": "", "name": "Prospects"})
    assert world.workspace.written[0][0] == "prospects/index.md"


def test_a_refused_name_keeps_what_was_typed(world):
    world.workspace = Writable(refuse=("A file with that name is already there.", 409))
    page = world.client(ADMIN).post("/workspace/files/new", headers=ORIGIN,
                                    data={"kind": "file", "folder": "notes", "name": "plan", "content": "keep me"})
    assert page.status_code == 409
    assert "A file with that name is already there." in page.text and "keep me" in page.text
    assert 'value="plan"' in page.text and "<dialog" in page.text and " open" in page.text


def test_a_bad_name_is_explained_before_the_engine_is_asked(world):
    world.workspace = Writable()
    page = world.client(ADMIN).post("/workspace/files/new", headers=ORIGIN,
                                    data={"kind": "file", "folder": "", "name": "run.py", "content": ""})
    assert page.status_code == 400 and world.workspace.written == [] and ".md" in page.text


def test_posts_from_other_sites_cannot_create_files(world):
    world.workspace = Writable()
    world.client(ADMIN).post("/workspace/files/new", data={"kind": "file", "folder": "", "name": "x"})
    assert world.workspace.written == []


def test_the_new_file_form_opens_from_a_link_without_script(world):
    page = world.client(ADMIN).get("/workspace?new=file&in=kg/entities/person").text
    assert "<dialog" in page and 'value="kg/entities/person" selected' in page


def test_the_tree_offers_new_file_and_folder_on_every_folder(world):
    page = world.client(ADMIN).get("/workspace").text
    assert 'data-ws-new="file"' in page and 'data-ws-new="folder"' in page and "data-ws-menu" in page
    assert 'aria-label="New file in Companies"' in page


# ---- rename, delete, download, find in folder (the right-click menu) ---------------------------------
from dialo_intel.workspace_create import renamed  # noqa: E402


@pytest.mark.parametrize(("source", "kind", "folder", "name", "target"), [
    ("notes/plan.md", "file", "notes", "Launch plan", "notes/launch-plan.md"),
    ("notes/plan.md", "file", "kg", "plan", "kg/plan.md"),                       # moved to another folder
    ("data/a.json", "file", "data", "b", "data/b.json"),                          # keeps its own ending
    ("kg/entities/person", "folder", "kg/entities", "People", "kg/entities/people"),
])
def test_renaming_follows_the_same_name_rules(source, kind, folder, name, target):
    assert renamed(source, kind, folder, name) == target


@pytest.mark.parametrize(("source", "kind", "folder", "name"), [
    ("notes/plan.md", "file", "notes", "plan"),                                   # nothing changes
    ("notes/plan.md", "file", "notes", "plan.py"),
    ("kg", "folder", "kg", "inside"),                                             # into itself
    ("notes/plan.md", "file", "", "../x"),
])
def test_renames_that_cannot_work_are_explained(source, kind, folder, name):
    assert isinstance(renamed(source, kind, folder, name), str) and not renamed(source, kind, folder, name).startswith(
        ("notes/", "kg/"))


class Managed(Writable):
    def __init__(self):
        super().__init__()
        self.moved, self.removed = [], []

    def move(self, source, target, slug=None):
        self.moved.append((source, target, slug))
        return {"from": source, "to": target, "sha": "abc"}

    def remove(self, path, slug=None):
        self.removed.append((path, slug))
        return {"path": path, "sha": "abc"}


def test_renaming_a_file_opens_it_under_its_new_name(world):
    world.workspace = Managed()
    done = world.client(ADMIN).post("/workspace/files/move", headers=ORIGIN, follow_redirects=False,
                                    data={"source": "notes/plan.md", "kind": "file", "folder": "notes",
                                          "name": "Launch plan", "open": "README.md,notes/plan.md"})
    assert world.workspace.moved == [("notes/plan.md", "notes/launch-plan.md", None)]
    assert done.status_code == 303 and "notes%2Flaunch-plan.md" in done.headers["location"]
    assert "notes%2Fplan.md" not in done.headers["location"]


def test_deleting_closes_its_tab_and_says_it_can_come_back(world):
    world.workspace = Managed()
    done = world.client(ADMIN).post("/workspace/files/delete", headers=ORIGIN, follow_redirects=False,
                                    data={"path": "notes/plan.md", "open": "README.md,notes/plan.md"})
    assert world.workspace.removed == [("notes/plan.md", None)]
    assert "notes%2Fplan.md" not in done.headers["location"] and "history" in done.headers["location"]


def test_deleting_needs_a_real_path(world):
    world.workspace = Managed()
    world.client(ADMIN).post("/workspace/files/delete", headers=ORIGIN, data={"path": "../etc"})
    world.client(ADMIN).post("/workspace/files/delete", data={"path": "notes/plan.md"})          # another site
    assert world.workspace.removed == []


def test_a_file_downloads_as_itself(world):
    got = world.client(ADMIN).get("/workspace/download?path=kg/entities/company/acme-corp.md")
    assert got.status_code == 200 and "Acme Corp" in got.text
    assert 'attachment; filename="acme-corp.md"' in got.headers["content-disposition"]


def test_a_folder_downloads_as_a_zip(world):
    import io
    import zipfile
    got = world.client(ADMIN).get("/workspace/download?path=kg&kind=folder")
    names = zipfile.ZipFile(io.BytesIO(got.content)).namelist()
    assert got.headers["content-type"] == "application/zip"
    assert sorted(names) == ["kg/entities/company/acme-corp.md", "kg/entities/person/jane-liu.md"]


def test_find_in_folder_only_looks_inside_that_folder(world):
    page = world.client(ADMIN).get("/workspace?q=hello&within=notes").text
    assert "notes/plan.md" in page and "README.md" not in page.split("ws-results")[1].split("</ul>")[0]
    assert "in Notes" in page


def test_redirects_keep_a_query_already_in_the_path():
    from dialo_intel.web_common import go
    location = go("/workspace?open=a.md&slug=team-1", error="Nope.").headers["location"]
    assert location.startswith("/workspace?open=a.md&slug=team-1&error=Nope.") and location.count("?") == 1
