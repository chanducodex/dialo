"""Workspace management: workspaces (new, attach, mount, rename, archive, delete), the workspace page (README,
purpose, members, invites, share, leave), joining by invite code, find file, the system workspace, upload and
a file's changes."""
from html import unescape

import pytest

from dialo_intel import web_workspace
from dialo_intel import workspace_manage as wm
from dialo_intel.workspace_client import WorkspaceError
from dialo_intel.web_common import Pages, make_templates
from dialo_intel.web_meetings import MeetingAccess
from tests.fakes import ORIGIN, World
from tests.test_workspace import FILES, FakeWorkspace

ADMIN = "admin@example.test"
PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 64


# ---- input checks -------------------------------------------------------------------------------------
@pytest.mark.parametrize("url, ok", [("https://github.com/acme/notes.git", True), ("https://github.com/acme/notes", True),
                                     ("http://github.com/acme/notes", False), ("https://u:p@github.com/a/b", False),
                                     ("git@github.com:a/b.git", False), ("https://github.com/a b", False),
                                     ("https://github.com", False), ("", False), ("https://x.example/" + "a" * 500, False),
                                     ("https://gitlab.com/acme/notes", True),
                                     ("https://169.254.169.254/latest/meta-data", False),   # cloud metadata
                                     ("https://10.0.0.5/acme/notes.git", False), ("https://127.0.0.1/a/b", False),
                                     ("https://[::ffff:192.168.1.4]/a/b", False), ("https://localhost/a/b", False),
                                     ("https://git.corp/acme/notes", False), ("https://gateway/a/b", False)])
def test_repository_links_must_be_plain_https(url, ok):
    assert (wm.clean_repo_url(url) is not None) is ok


@pytest.mark.parametrize("ref, ok", [("main", True), ("release/1.2", True), ("v1.0.0", True), ("", True),
                                     ("../x", False), ("-x", False), ("a b", False), ("a" * 101, False)])
def test_refs(ref, ok):
    assert (wm.clean_ref(ref) is not None) is ok


def test_names_codes_ids_and_subjects():
    assert wm.clean_name("  Team  notes ") == "Team notes" and wm.clean_name("\x00") is None
    assert wm.clean_name("x" * 81) is None
    assert wm.clean_code(" AbC_-123456789012345 ") == "AbC_-123456789012345" and wm.clean_code("short") is None
    assert wm.clean_code("has space in it 12345") is None
    assert wm.clean_id("inv_123ab") == "inv_123ab" and wm.clean_id("../x") is None
    assert wm.clean_subject("42") == "42" and wm.clean_subject("a/b") is None


def test_invite_emails_are_checked_and_capped():
    assert wm.clean_emails("a@x.example, B@Y.example\nc@z.example") == ["a@x.example", "b@y.example", "c@z.example"]
    assert wm.clean_emails("") == []
    with pytest.raises(ValueError):
        wm.clean_emails("not-an-email")
    with pytest.raises(ValueError):
        wm.clean_emails(",".join(f"p{i}@x.example" for i in range(51)))


@pytest.mark.parametrize("name, data, ctype, ok", [
    ("notes.md", b"# Hi", "text/markdown", True),
    ("data.csv", b"a,b\n1,2", "text/csv", True),
    ("pic.png", PNG, "image/png", True),
    ("pic.png", b"not a png", "image/png", False),           # the bytes must match the type
    ("evil.svg", b"<svg onload=alert(1)>", "image/svg+xml", False),
    ("run.exe", b"MZ", "application/octet-stream", False),
    ("big.md", b"x" * (2 * 1024 * 1024 + 1), "text/markdown", False),
    ("bad.md", b"\xff\xfe\xfa", "text/markdown", False),       # text must be UTF-8
    ("", b"x", "text/plain", False),
])
def test_uploads_are_limited_to_small_text_and_images(name, data, ctype, ok):
    if ok:
        safe, kind = wm.check_upload(name, data, ctype)
        assert safe == name and kind
    else:
        with pytest.raises(ValueError):
            wm.check_upload(name, data, ctype)


def test_upload_names_lose_folders():
    assert wm.check_upload("../../etc/notes.md", b"# x", "text/markdown")[0] == "notes.md"
    assert wm.check_upload("C:\\temp\\a b.md", b"# x", "text/markdown")[0] == "a b.md"


# ---- find, changes and rows --------------------------------------------------------------------------
def test_find_ranks_file_names_before_paths_across_workspaces():
    trees = {"": FILES, "team": ["acme/plan.md", "kg/entities/company/acme-holdings.md"]}
    found = wm.find_files("acme", trees, {"": "Personal", "team": "Team"})
    assert [(f["slug"], f["path"]) for f in found][:3] == [("", "kg/entities/company/acme-corp.md"),
                                                           ("team", "kg/entities/company/acme-holdings.md"),
                                                           ("team", "acme/plan.md")]
    assert found[0]["label"] == "Personal" and wm.find_files("", trees, {}) == []


def test_a_files_changes_list_its_commits_and_whether_it_is_edited():
    git = {"changes": [{"path": "notes/plan.md", "kind": "M"}],
           "commits": [{"sha": "aaa1111", "msg": "a", "files": ["notes/plan.md"]},
                       {"sha": "bbb2222", "msg": "b", "files": ["README.md"]}]}
    changes = wm.file_changes("notes/plan.md", git)
    assert changes["uncommitted"] == "M" and [c["sha"] for c in changes["commits"]] == ["aaa1111"]
    assert wm.file_changes("README.md", git)["uncommitted"] is None


def test_workspace_rows_merge_own_slots_and_shared_ones():
    rows = wm.workspace_rows({"slots": {"old": {"name": "Old notes", "archived": True},
                                        "team": {"name": "Team", "repo": "https://github.com/a/b"}},
                              "active_set": ["team"]},
                             [{"slug": "", "primary": True, "name": "Personal"}, {"slug": "team", "name": "Team"}],
                             [{"workspace_id": "acme-deal", "role": "contributor"}])
    by = {r["slug"]: r for r in rows}
    assert by[""]["primary"] and by["team"]["mounted"] and not by["old"]["mounted"] and by["old"]["archived"]
    assert by["acme-deal"]["shared"] and by["acme-deal"]["role"] == "contributor"


# ---- the pages -------------------------------------------------------------------------------------------
class FakeManaged(FakeWorkspace):
    def __init__(self):
        super().__init__()
        self.purpose_text, self.member_rows, self.invite_rows = "Deal notes for Acme", [], []
        self.preview = {"workspace_id": "acme-deal", "purpose": "Acme deal room", "role": "contributor",
                        "shared_by": "lead@atlas.example", "valid": True, "reason": None, "expires_at": 1999999999}

    def attached(self):
        return {"slots": {"team": {"name": "Team"}}, "active_set": ["team"], "published_url": None}

    def shared(self):
        return [{"workspace_id": "acme-deal", "role": "owner"}]

    def active(self):
        return [{"slug": "", "name": "Personal", "primary": True}, {"slug": "team", "name": "Team"},
                {"slug": "acme-deal", "name": "acme-deal", "role": "owner"}]

    def tree(self, slug=None, hidden=False):
        return ["deal/plan.md", "README.md"] if slug == "acme-deal" else list(self.files)

    def _record(self, *call):
        self.calls.append(call)
        return {}

    def new(self, name=None): return self._record("new", name)
    def attach(self, repo, ref=None, token=None): return self._record("attach", repo, ref, bool(token))
    def mount(self, slug, on): return self._record("mount", slug, on)
    def mount_shared(self, workspace_id, on): return self._record("mount_shared", workspace_id, on)
    def rename(self, slug, name): return self._record("rename", slug, name)
    def archive(self, slug, archived): return self._record("archive", slug, archived)
    def delete(self, slug): return self._record("delete", slug)
    def unshare(self, workspace_id): return self._record("unshare", workspace_id)
    def leave(self, workspace_id): return self._record("leave", workspace_id)
    def remove_member(self, workspace_id, subject): return self._record("remove", workspace_id, subject)
    def set_role(self, workspace_id, subject, role): return self._record("role", workspace_id, subject, role)
    def revoke_invite(self, workspace_id, invite_id): return self._record("revoke", workspace_id, invite_id)

    def purpose(self, slug=None):
        return self.purpose_text

    def set_purpose(self, purpose, slug=None):
        self.calls.append(("purpose", purpose, slug))
        self.purpose_text = purpose
        return purpose

    def share(self, slug):
        self.calls.append(("share", slug))
        return "acme-deal"

    def members(self, workspace_id):
        return self.member_rows

    def invites(self, workspace_id):
        return self.invite_rows

    def mint_invite(self, workspace_id, expires_in_sec, max_uses, emails):
        self.calls.append(("mint", workspace_id, expires_in_sec, max_uses, tuple(emails)))
        return {"id": "inv_1", "token": "TOKENtoken1234567890abcdef", "expires_at": 1999999999, "max_uses": max_uses}

    def preview_invite(self, code):
        return self.preview if code == "GOODcode1234567890abcdef" else None

    def accept_invite(self, code):
        self.calls.append(("accept", code))
        return {"workspace_id": "acme-deal", "role": "contributor"}

    def upload(self, name, content, content_type):
        self.calls.append(("upload", name, len(content), content_type))
        return {"name": f"abc-{name}", "path": f"uploads/abc-{name}"}


@pytest.fixture
def world(tmp_path, monkeypatch):
    w = World(tmp_path)
    w.workspace = FakeManaged()
    monkeypatch.setattr(web_workspace, "client_for", lambda settings, user: w.workspace)
    if not any(getattr(route, "path", "") == "/workspace" for route in w.app.routes):   # until web.py wires it
        page = Pages(make_templates())
        w.app.include_router(web_workspace.workspace_router(w.service, w.accounts, w.settings, page,
                                                            MeetingAccess(w.service, w.accounts)))
    return w


def test_the_manage_page_lists_own_and_shared_workspaces(world):
    page = unescape(world.client(ADMIN).get("/workspace/manage").text)
    assert "Personal" in page and "Team" in page and "acme-deal" in page and "New workspace" in page
    assert "Attach a git repository" in page


@pytest.mark.parametrize("path, data, call", [
    ("/workspace/new", {"name": "Deal room"}, ("new", "Deal room")),
    ("/workspace/attach", {"repo": "https://github.com/acme/notes", "ref": "main", "token": "ghp_x"},
     ("attach", "https://github.com/acme/notes", "main", True)),
    ("/workspace/mount", {"slug": "team", "on": "0"}, ("mount", "team", False)),
    ("/workspace/mount", {"slug": "team", "on": "1"}, ("mount", "team", True)),
    ("/workspace/mount", {"ws": "acme-deal", "on": "0"}, ("mount_shared", "acme-deal", False)),
    ("/workspace/rename", {"slug": "team", "name": "Team notes"}, ("rename", "team", "Team notes")),
    ("/workspace/archive", {"slug": "team", "archived": "1"}, ("archive", "team", True)),
    ("/workspace/archive", {"slug": "team", "archived": "0"}, ("archive", "team", False)),
    ("/workspace/delete", {"slug": "team", "confirm": "team"}, ("delete", "team")),
    ("/workspace/leave", {"ws": "acme-deal"}, ("leave", "acme-deal")),
    ("/workspace/unshare", {"ws": "acme-deal"}, ("unshare", "acme-deal")),
])
def test_workspace_actions_reach_the_engine(world, path, data, call):
    world.client(ADMIN).post(path, data=data, headers=ORIGIN)
    assert world.workspace.calls[-1] == call


def test_bad_input_never_reaches_the_engine(world):
    browser = world.client(ADMIN)
    for path, data in (("/workspace/attach", {"repo": "http://evil.example/x"}),
                       ("/workspace/delete", {"slug": "team", "confirm": "nope"}),
                       ("/workspace/rename", {"slug": "../x", "name": "a"}),
                       ("/workspace/mount", {"slug": "", "on": "1"})):
        page = unescape(browser.post(path, data=data, headers=ORIGIN).text)
        assert "banner err" in page, path
    assert world.workspace.calls == []


def test_the_attach_token_is_never_shown_or_put_in_a_url(world):
    done = world.client(ADMIN).post("/workspace/attach", data={"repo": "https://github.com/acme/notes",
                                                               "token": "ghp_secretsecret"}, headers=ORIGIN,
                                    follow_redirects=False)
    assert "ghp_" not in done.headers["location"]


def test_the_workspace_page_shows_readme_purpose_members_and_invites(world):
    world.workspace.member_rows = [{"subject": "7", "role": "owner", "email": "lead@atlas.example"},
                                   {"subject": "9", "role": "contributor", "email": "rep@atlas.example"}]
    world.workspace.invite_rows = [{"id": "inv_9", "role": "contributor", "mode": "restricted",
                                    "allowed_emails": ["x@atlas.example"], "uses": 0, "max_uses": 1,
                                    "expires_at": 1999999999, "revoked": False}]
    page = unescape(world.client(ADMIN).get("/workspace/about?ws=acme-deal").text)
    assert "Deal notes for Acme" in page and "Hello" in page
    assert "rep@atlas.example" in page and "Can edit" in page and "x@atlas.example" in page and "Revoke" in page


def test_purpose_members_roles_and_revoke(world):
    browser = world.client(ADMIN)
    browser.post("/workspace/purpose", data={"ws": "acme-deal", "purpose": "Everything about the Acme deal"},
                 headers=ORIGIN)
    assert world.workspace.calls[-1] == ("purpose", "Everything about the Acme deal", "acme-deal")
    browser.post("/workspace/members/role", data={"ws": "acme-deal", "subject": "9", "role": "viewer"}, headers=ORIGIN)
    assert world.workspace.calls[-1] == ("role", "acme-deal", "9", "viewer")
    browser.post("/workspace/members/remove", data={"ws": "acme-deal", "subject": "9"}, headers=ORIGIN)
    assert world.workspace.calls[-1] == ("remove", "acme-deal", "9")
    browser.post("/workspace/invites/revoke", data={"ws": "acme-deal", "invite_id": "inv_9"}, headers=ORIGIN)
    assert world.workspace.calls[-1] == ("revoke", "acme-deal", "inv_9")
    bad = unescape(browser.post("/workspace/members/role", data={"ws": "acme-deal", "subject": "9", "role": "god"},
                                headers=ORIGIN).text)
    assert "banner err" in bad and world.workspace.calls[-1][0] == "revoke"


def test_sharing_then_inviting_shows_the_code_once_and_never_in_a_url(world):
    browser = world.client(ADMIN)
    shared = browser.post("/workspace/share", data={"slug": "team"}, headers=ORIGIN, follow_redirects=False)
    assert world.workspace.calls[-1] == ("share", "team") and "ws=acme-deal" in shared.headers["location"]
    made = browser.post("/workspace/invites/new", data={"ws": "acme-deal", "emails": "rep@atlas.example",
                                                        "days": "3", "uses": "2"}, headers=ORIGIN)
    assert made.status_code == 200 and world.workspace.calls[-1] == ("mint", "acme-deal", 3 * 86400, 2,
                                                                     ("rep@atlas.example",))
    assert "TOKENtoken1234567890abcdef" in made.text and 'data-copy="invite-text"' in made.text
    assert "TOKENtoken" not in browser.get("/workspace/about?ws=acme-deal").text


def test_joining_shows_who_and_what_before_accepting(world):
    browser = world.client(ADMIN)
    assert "invite code" in browser.get("/workspace/join").text.lower()
    consent = unescape(browser.post("/workspace/join", data={"code": "GOODcode1234567890abcdef"}, headers=ORIGIN).text)
    assert "lead@atlas.example" in consent and "Acme deal room" in consent and "Accept" in consent
    assert not any(c[0] == "accept" for c in world.workspace.calls)
    browser.post("/workspace/join/accept", data={"code": "GOODcode1234567890abcdef"}, headers=ORIGIN)
    assert world.workspace.calls[-1] == ("accept", "GOODcode1234567890abcdef")
    unknown = unescape(browser.post("/workspace/join", data={"code": "WRONGcode234567890abcdef"}, headers=ORIGIN).text)
    assert "doesn't work" in unknown


def test_an_expired_invite_cannot_be_accepted(world):
    world.workspace.preview = {**world.workspace.preview, "valid": False, "reason": "expired"}
    page = unescape(world.client(ADMIN).post("/workspace/join", data={"code": "GOODcode1234567890abcdef"},
                                             headers=ORIGIN).text)
    assert "expired" in page and 'action="/workspace/join/accept"' not in page


def test_find_searches_every_mounted_workspace(world):
    page = unescape(world.client(ADMIN).get("/workspace?q=plan").text)
    assert "notes/plan.md" in page and "deal/plan.md" in page and "acme-deal" in page


def test_the_system_workspace_is_hidden_until_asked_for(world):
    browser = world.client(ADMIN)
    assert "slug=_system" not in browser.get("/workspace").text
    assert "slug=_system" in browser.get("/workspace?system=1").text
    assert browser.get("/workspace?slug=_system&system=1").status_code == 200


def test_uploads_go_in_and_open(world):
    browser = world.client(ADMIN)
    done = browser.post("/workspace/upload", files={"file": ("pic.png", PNG, "image/png")}, headers=ORIGIN,
                        follow_redirects=False)
    assert world.workspace.calls[-1] == ("upload", "pic.png", len(PNG), "image/png")
    assert "uploads%2Fabc-pic.png" in done.headers["location"]
    refused = unescape(browser.post("/workspace/upload", files={"file": ("x.svg", b"<svg/>", "image/svg+xml")},
                                    headers=ORIGIN).text)
    assert "banner err" in refused and world.workspace.calls[-1][0] == "upload" and len(world.workspace.calls) == 1


def test_an_open_file_shows_its_changes(world):
    page = unescape(world.client(ADMIN).get("/workspace?f=README.md&open=README.md").text)
    assert "Changes" in page and "commit=fef859a" in page and "path=README.md" in page


def test_engine_refusals_are_shown_not_crashed(world):
    def refuse(*_a, **_k):
        raise WorkspaceError("Only the owner can do that.", 403)
    world.workspace.leave = refuse
    page = unescape(world.client(ADMIN).post("/workspace/leave", data={"ws": "acme-deal"}, headers=ORIGIN).text)
    assert "Only the owner can do that." in page
