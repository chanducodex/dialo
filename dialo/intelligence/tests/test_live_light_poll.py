"""While the real-time transcript streams, each check of a live page is one small state request; the page itself is
fetched only when that state changed. Runs static/live.js in node against a stand-in page and network."""
import json
import shutil
import subprocess

import pytest

from dialo_intel.web_common import HERE

SCRIPT = HERE / "static" / "live.js"
HARNESS = r"""
const fs = require("fs");
const timers = [];
const calls = [];
let answer = "abc";
const attrs = {"data-live-state": "live||||audio", "data-live-poll": "10", "data-live-sig": "abc",
               "data-live-sig-url": "/meetings/6/live/state"};
const marker = {getAttribute: (n) => (n in attrs ? attrs[n] : null), hasAttribute: (n) => n in attrs};
const freshAttrs = () => ({...attrs, "data-live-sig": answer});
global.window = global;
global.history = {replaceState() {}, state: null};
global.location = {pathname: "/meetings/6", search: "", hash: "", href: "/meetings/6", reload() { calls.push("reload"); }};
global.CustomEvent = function (name) { this.type = name; };
global.document = {
  hidden: false, activeElement: null,
  body: {getAttribute: (n) => (n === "data-live-stream" ? "on" : null)},
  querySelector: (s) => (s === "[data-live-state]" ? marker : null),
  querySelectorAll: () => [], getElementById: () => null,
  addEventListener() {}, dispatchEvent() {},
};
global.setTimeout = (fn) => { timers.push(fn); return timers.length; };
global.clearTimeout = () => {};
global.DOMParser = function () {};
global.DOMParser.prototype.parseFromString = function () {
  const a = freshAttrs();
  const m = {getAttribute: (n) => (n in a ? a[n] : null), hasAttribute: (n) => n in a};
  return {querySelector: (s) => (s === "[data-live-state]" ? m : null), querySelectorAll: () => []};
};
global.FormData = function () {};
global.fetch = (url) => {
  calls.push(url);
  const state = url === "/meetings/6/live/state";
  return Promise.resolve({ok: true, status: 200, url: "http://dialo.test" + url,
    json: () => Promise.resolve({sig: answer}), text: () => Promise.resolve("<html></html>")});
};
eval(fs.readFileSync(process.argv[2], "utf8"));
const settle = () => new Promise((r) => setImmediate(r));
async function tick() { const fn = timers.shift(); fn(); for (let i = 0; i < 10; i++) { await settle(); } }
(async () => {
  const seen = [];
  await tick(); seen.push(calls.splice(0));
  await tick(); seen.push(calls.splice(0));
  answer = "def";
  await tick(); seen.push(calls.splice(0));
  await tick(); seen.push(calls.splice(0));
  console.log(JSON.stringify(seen));
})();
"""


@pytest.mark.skipif(shutil.which("node") is None, reason="node is not installed")
def test_one_light_request_per_check_and_the_page_only_when_the_state_changed(tmp_path):
    harness = tmp_path / "harness.js"
    harness.write_text(HARNESS, encoding="utf-8")
    done = subprocess.run(["node", str(harness), str(SCRIPT)], capture_output=True, text=True, timeout=60)
    assert done.returncode == 0, done.stderr
    rounds = json.loads(done.stdout.strip().splitlines()[-1])
    state = "/meetings/6/live/state"
    assert rounds == [[state], [state], [state, "/meetings/6"], [state]]
