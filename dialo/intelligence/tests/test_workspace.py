"""Workspace: the person's git-backed notes (files as tabs, git state, GitHub sync, Ask about a file)."""
from html import unescape

import pytest

from dialo_intel import web_workspace
from dialo_intel.workspace_client import WorkspaceError, clean_path, clean_sha, clean_slug
from dialo_intel.workspace_view import (build_tree, diff_lines, parse_frontmatter, render_markdown, resolve_wikilink,
                                        tabs)
from dialo_intel.web_common import Pages, make_templates
from dialo_intel.web_meetings import MeetingAccess
from tests.fakes import ORIGIN, World

ADMIN = "admin@example.test"
FILES = ["README.md", "kg/entities/company/acme-corp.md", "kg/entities/person/jane-liu.md", "notes/plan.md",
         "views/meeting.tsx"]
DOC = """---
type: company
name: Acme Corp
---
# Acme Corp

Champion is [[jane-liu]]; see [[missing-page]] and [the site](https://acme.example/about).
- one
- two

```python
print("<b>x</b>")
```
<script>alert(1)</script> [bad](javascript:alert(1))
"""


# ---- path, slug and sha checks -------------------------------------------------------------------
@pytest.mark.parametrize("path", ["README.md", "kg/entities/company/acme-corp.md", " notes/plan.md "])
def test_good_paths_pass(path):
    assert clean_path(path) == path.strip()


@pytest.mark.parametrize("path", ["", "../etc/passwd", "a/../../b", "/etc/passwd", "C:/x", "a\\b", "a//b",
                                  "a/\x00b", "x" * 301, ".git/config", "a/.git/HEAD"])
def test_bad_paths_are_refused(path):
    assert clean_path(path) is None


def test_slugs_and_shas_are_checked():
    assert clean_slug("team-notes_2") == "team-notes_2" and clean_slug("../x") is None and clean_slug("") is None
    assert clean_sha("fef859a") == "fef859a" and clean_sha("HEAD;rm") is None and clean_sha("") is None


def test_the_engines_agent_commits_show_as_the_dialo_agent():
    """The engine's agent commits as "vexa-agent": the git panel, the Changes list and a commit say Dialo agent."""
    import httpx
    from dialo_intel.workspace_client import WorkspaceClient

    def engine(request):
        if request.url.path.endswith("/git/show"):
            return httpx.Response(200, json={"sha": "30af17a", "author": "vexa agent", "diff": "+x", "truncated": False})
        return httpx.Response(200, json={"branch": "master", "changes": [],
                                         "commits": [{"sha": "30af17a", "msg": "seed", "author": "vexa-agent"},
                                                     {"sha": "1b2c3d4", "msg": "notes", "author": "Priya Nair"}]})

    client = WorkspaceClient("http://engine", "key", client=httpx.Client(base_url="http://engine",
                                                                       transport=httpx.MockTransport(engine)))
    assert [c["author"] for c in client.git()["commits"]] == ["Dialo agent", "Priya Nair"]
    assert client.show("30af17a")["author"] == "Dialo agent"


# ---- rendering ----------------------------------------------------------------------------------
def test_frontmatter_is_split_from_the_body():
    meta, body = parse_frontmatter(DOC)
    assert meta == [("type", "company"), ("name", "Acme Corp")] and body.lstrip().startswith("# Acme Corp")
    assert parse_frontmatter("no meta") == ([], "no meta")


def test_markdown_is_escaped_and_only_safe_links_survive():
    _meta, body = parse_frontmatter(DOC)
    html = str(render_markdown(body, FILES, open_list=["README.md"]))
    assert '<h2 class="md-h1">Acme Corp</h2>' in html and "<li>one</li>" in html
    assert "<script>" not in html and "&lt;script&gt;" in html
    assert 'href="javascript' not in html
    assert 'href="https://acme.example/about"' in html and 'rel="noopener noreferrer"' in html
    assert "kg%2Fentities%2Fperson%2Fjane-liu.md" in html             # the wikilink opens that file as a tab
    assert 'class="wikilink missing"' in html                       # unknown targets don't become links
    assert "&lt;b&gt;x&lt;/b&gt;" in html and "<pre><code>" in html     # code is shown, never run


@pytest.mark.parametrize("target, found", [("jane-liu", "kg/entities/person/jane-liu.md"),
                                           ("company/acme-corp", "kg/entities/company/acme-corp.md"),
                                           ("README", "README.md"), ("README.md", "README.md"),
                                           ("Jane Liu", "kg/entities/person/jane-liu.md"),
                                           ("Acme Corp", "kg/entities/company/acme-corp.md"),
                                           ("nobody", None), ("../README", None)])
def test_wikilinks_resolve_by_name_or_path(target, found):
    assert resolve_wikilink(target, FILES) == found


def test_the_tree_groups_folders_before_files():
    rows = build_tree(FILES)
    assert [(r.name, r.depth, r.folder) for r in rows][:3] == [("kg", 0, True), ("entities", 1, True), ("company", 2, True)]
    assert rows[-1].name == "README.md" and rows[-1].path == "README.md"


def test_tabs_keep_order_drop_unknown_and_mark_the_active_one():
    shown = tabs("README.md,notes/plan.md,../x,nope.md,README.md", "notes/plan.md", FILES)
    assert [t.path for t in shown] == ["README.md", "notes/plan.md"]
    assert [t.active for t in shown] == [False, True]
    assert "open=README.md" in shown[1].close_url and "notes%2Fplan.md" not in shown[1].close_url
    added = tabs("README.md", "views/meeting.tsx", FILES)
    assert [t.path for t in added] == ["README.md", "views/meeting.tsx"] and added[1].active


def test_diff_lines_are_classified():
    kinds = [k for k, _ in diff_lines("diff --git a/x b/x\n@@ -1 +1 @@\n-old\n+new\n same")]
    assert kinds == ["head", "hunk", "del", "add", "ctx"]


# ---- the page --------------------------------------------------------------------------------------
class FakeWorkspace:
    def __init__(self, files=FILES, branch="master"):
        self.files, self.branch = list(files), branch
        self.calls, self.token_set = [], False

    def close(self):
        pass

    def tree(self, slug=None, hidden=False):
        return list(self.files)

    def file(self, path, slug=None):
        return DOC if path == "kg/entities/company/acme-corp.md" else ("# Hello" if path in self.files else None)

    def git(self, slug=None):
        return {"branch": self.branch, "changes": [{"path": "notes/plan.md", "kind": "M"}],
                "commits": [{"sha": "fef859a", "msg": "seed", "when": "2 hours ago", "author": "you", "files": ["README.md"]}]}

    def show(self, sha, path=None, slug=None):
        return {"sha": sha, "path": path, "diff": "@@ -1 +1 @@\n-old\n+new", "truncated": False}

    def remote(self, slug=None):
        return {"has_home": True, "url": "https://github.com/example/notes.git", "branch": "master", "ahead": 2, "behind": 0}

    def token_status(self):
        return {"set": self.token_set}

    def save_token(self, token):
        self.calls.append(("token", bool(token)))
        self.token_set = bool(token)
        return {"set": self.token_set}

    def push(self, slug=None):
        self.calls.append(("push", slug))
        return {"branch": "master", "head_sha": "abc1234"}

    def pull(self, slug=None):
        self.calls.append(("pull", slug))
        return {"updated": True, "behind_before": 3}

    def publish(self, repo_name, private=True, slug=None):
        self.calls.append(("publish", repo_name, private))
        if repo_name == "taken":
            raise WorkspaceError("A repository with that name already exists.", 409)
        return {"repo_url": f"https://github.com/example/{repo_name}"}

    def init(self):
        self.calls.append(("init",))
        return {"seeded": True}

    def active(self):
        return [{"slug": "", "name": "Personal", "primary": True}]


@pytest.fixture
def world(tmp_path, monkeypatch):
    w = World(tmp_path)
    w.workspace = FakeWorkspace()
    monkeypatch.setattr(web_workspace, "client_for", lambda settings, user: w.workspace)
    if not any(getattr(route, "path", "") == "/workspace" for route in w.app.routes):   # until web.py wires it
        page = Pages(make_templates())
        w.app.include_router(web_workspace.workspace_router(w.service, w.accounts, w.settings, page,
                                                            MeetingAccess(w.service, w.accounts)))
    return w


def test_the_workspace_shows_files_tabs_and_git(world):
    raw = world.client(ADMIN).get("/workspace?open=README.md,kg/entities/company/acme-corp.md"
                                  "&f=kg/entities/company/acme-corp.md").text
    page = unescape(raw)
    assert "acme-corp.md" in page and '<h2 class="md-h1">Acme Corp</h2>' in page and "Acme Corp" in page
    assert "master" in page and "seed" in page and "notes/plan.md" in page and "2 ahead" in page
    assert "<script>alert(1)</script>" not in raw and "&lt;script&gt;alert(1)&lt;/script&gt;" in raw
    assert 'href="javascript' not in raw


def test_opening_nothing_shows_the_readme(world):
    page = world.client(ADMIN).get("/workspace").text
    assert "Hello" in page and 'aria-selected="true"' in page


def test_a_missing_file_is_explained(world):
    page = world.client(ADMIN).get("/workspace?f=notes/plan.md&open=notes/plan.md").text
    assert "Hello" in page
    gone = world.client(ADMIN).get("/workspace?f=../secret").text
    assert "../secret" not in gone


def test_a_commit_diff_is_shown(world):
    page = world.client(ADMIN).get("/workspace?commit=fef859a").text
    assert 'class="d-add"' in page and "fef859a" in page


def test_an_empty_workspace_offers_to_create_it(world):
    world.workspace.files, world.workspace.branch = [], ""
    browser = world.client(ADMIN)
    assert "Create my workspace" in browser.get("/workspace").text
    browser.post("/workspace/init", headers=ORIGIN)
    assert ("init",) in world.workspace.calls


def test_the_token_is_write_only(world):
    browser = world.client(ADMIN)
    saved = browser.post("/workspace/token", data={"token": "ghp_secretsecretsecret"}, headers=ORIGIN,
                         follow_redirects=False)
    assert "ghp_" not in saved.headers["location"] and world.workspace.calls[-1] == ("token", True)
    page = browser.get("/workspace").text
    assert "ghp_secret" not in page and "A GitHub token is saved" in page
    browser.post("/workspace/token", data={"token": "", "clear": "1"}, headers=ORIGIN)
    assert world.workspace.calls[-1] == ("token", False)


def test_push_pull_and_publish(world):
    browser = world.client(ADMIN)
    assert "Pushed" in unescape(browser.post("/workspace/push", headers=ORIGIN).text)
    assert "Pulled" in unescape(browser.post("/workspace/pull", headers=ORIGIN).text)
    done = unescape(browser.post("/workspace/publish", data={"repo_name": "team-notes"}, headers=ORIGIN).text)
    assert "Published" in done and ("publish", "team-notes", True) in world.workspace.calls
    bad = unescape(browser.post("/workspace/publish", data={"repo_name": "no spaces!"}, headers=ORIGIN).text)
    assert "letters, numbers" in bad
    taken = unescape(browser.post("/workspace/publish", data={"repo_name": "taken"}, headers=ORIGIN).text)
    assert "already exists" in taken


def test_posts_from_other_sites_are_refused(world):
    browser = world.client(ADMIN)
    refused = browser.post("/workspace/push", headers={"origin": "https://evil.example"})
    assert refused.status_code == 403 and ("push", None) not in world.workspace.calls


def test_asking_about_a_file_quotes_only_what_it_says(world, monkeypatch):
    class Llm:
        def complete_json(self, **kw):
            assert "QUESTION:\nWho is the champion?" in kw["stdin_text"] and "Acme Corp" in kw["stdin_text"]
            return {"answer": "Jane Liu.", "citations": [{"where": "Acme Corp", "quote": "Champion is"},
                                                          {"where": "x", "quote": "made up words"}]}
    world.service.ask_llm = Llm()
    page = unescape(world.client(ADMIN).post("/workspace/ask", data={
        "question": "Who is the champion?", "path": "kg/entities/company/acme-corp.md"}, headers=ORIGIN).text)
    assert "Jane Liu." in page and "Champion is" in page and "made up words" not in page


def test_signed_out_people_are_sent_to_sign_in(world):
    response = world.client().get("/workspace", follow_redirects=False)
    assert response.status_code == 303 and "/login" in response.headers["location"]
