"""The bell, checked every 30 s by the frame script: the count is redrawn, a fresh lobby alert pops up once as a
browser notification, and a tab left open stops checking once the server's window is over (so it can't keep a
session in use). Runs static/frame.js in node against a stand-in page, network and clock."""
import json
import shutil
import subprocess

import pytest

from dialo_intel.web_common import HERE

SCRIPT = HERE / "static" / "frame.js"
HARNESS = r"""
const fs = require("fs");
let now = 1_000_000, intervals = [], cleared = 0, fetched = 0, shown = [];
let answer = {unread: 2, check_for_s: 90,
              latest: {id: 7, kind: "notetaker", text: "Renewal: admit Dialo Notetaker", link: "/meetings/6", fresh: true}};
function element() {
  const el = {attrs: {}, children: [], textContent: "", className: "",
    setAttribute(n, v) { this.attrs[n] = String(v); }, getAttribute(n) { return this.attrs[n]; },
    appendChild(c) { this.children.push(c); c.parentNode = this; return c; },
    removeChild(c) { this.children = this.children.filter((x) => x !== c); },
    querySelector(s) { return s === ".badge" ? (this.children.find((c) => c.className === "badge") || null) : null; }};
  return el;
}
const bell = element();
global.window = global;
global.Date.now = () => now;
global.location = {hash: "", pathname: "/home", search: ""};
global.localStorage = {store: {}, getItem(k) { return this.store[k] || null; }, setItem(k, v) { this.store[k] = v; }};
global.matchMedia = () => ({matches: false, addEventListener() {}});
global.requestAnimationFrame = () => 0;
global.cancelAnimationFrame = () => {};
global.addEventListener = () => {};
global.focus = () => {};
global.Notification = function (title, options) { shown.push(options.body); this.close = () => {}; };
global.Notification.permission = "granted";
global.document = {
  readyState: "complete", documentElement: element(),
  querySelector: (s) => (s === "a.bell" ? bell : null),
  querySelectorAll: () => [], getElementById: () => null, createElement: () => element(),
  addEventListener() {},
};
global.setInterval = (fn) => { intervals.push(fn); return intervals.length; };
global.clearInterval = () => { cleared += 1; };
global.fetch = (url) => {
  fetched += 1;
  if (url !== "/notifications/unread.json") { throw new Error("unexpected " + url); }
  return Promise.resolve({ok: true, json: () => Promise.resolve(answer)});
};
eval(fs.readFileSync(process.argv[2], "utf8"));
const settle = () => new Promise((r) => setImmediate(r));
async function check(advance_s) { now += advance_s * 1000; intervals[0](); for (let i = 0; i < 5; i++) { await settle(); } }
(async () => {
  const seen = [];
  await check(30);
  const badge = bell.querySelector(".badge");
  seen.push({fetched, badge: badge && badge.textContent, label: bell.attrs["aria-label"], shown: shown.slice()});
  await check(30);                                         // the same alert again: no second pop-up
  seen.push({fetched, shown: shown.length});
  await check(60);                                         // past the server's 90 s window: no more checks
  seen.push({fetched, cleared});
  console.log(JSON.stringify(seen));
})();
"""


@pytest.mark.skipif(shutil.which("node") is None, reason="node is not installed")
def test_the_bell_redraws_alerts_once_and_stops_after_the_servers_window(tmp_path):
    harness = tmp_path / "harness.js"
    harness.write_text(HARNESS, encoding="utf-8")
    done = subprocess.run(["node", str(harness), str(SCRIPT)], capture_output=True, text=True, timeout=60)
    assert done.returncode == 0, done.stderr
    first, second, third = json.loads(done.stdout.strip().splitlines()[-1])
    assert first == {"fetched": 1, "badge": "2", "label": "Notifications, 2 unread",
                     "shown": ["Renewal: admit Dialo Notetaker"]}
    assert second == {"fetched": 2, "shown": 1}
    assert third == {"fetched": 2, "cleared": 1}
