// Dialo by Atlas Systems: where a person's Dialo AI question is in the line. No inline scripts (CSP: script-src 'self').
//   Quick ask: a question still being answered ([data-ask-pending]) asks GET /ask/pending every few seconds, shows its
//   place in [data-ask-status] ("You're next", "2 questions ahead of yours") and opens /ask again when the answer is in.
//   Every other page: a form that waits on Dialo AI (data-loading-panel) shows the question's place in its loading
//   panel while the request waits its turn, from GET /ai/queue. Text from the server is set with textContent only.
(function () {
  "use strict";
  var EVERY_MS = 2500;
  var GIVE_UP_MS = 10 * 60 * 1000;          // a page left open stops asking after ten minutes

  function ask(url, done) {
    if (!window.fetch) { return; }
    window.fetch(url, { credentials: "same-origin", cache: "no-store", headers: { "Accept": "application/json" } })
      .then(function (response) { return response.ok ? response.json() : null; })
      .then(function (body) { if (body) { done(body); } })
      .catch(function () { /* the next round tries again */ });
  }

  function every(work) {
    var started = Date.now();
    var timer = window.setInterval(function () {
      if (Date.now() - started > GIVE_UP_MS) { window.clearInterval(timer); return; }
      work(function () { window.clearInterval(timer); });
    }, EVERY_MS);
    window.addEventListener("pagehide", function () { window.clearInterval(timer); });
  }

  // ---- Quick ask: a question answered in the background ------------------------------------------------------------
  function followPending(card) {
    var status = card.querySelector("[data-ask-status]");
    every(function (stop) {
      ask("/ask/pending", function (body) {
        if (!body.pending) { stop(); window.location.assign("/ask"); return; }
        if (status && body.status) { status.textContent = body.status; }
      });
    });
  }

  // ---- any page that waits on Dialo AI: its place in the line, in the loading panel -----------------------------------
  function noteFor(panel) {
    var note = panel.querySelector("[data-queue-note]");
    if (!note) {
      note = document.createElement("p");
      note.className = "muted small";
      note.setAttribute("data-queue-note", "");
      note.setAttribute("aria-live", "polite");
      panel.appendChild(note);
    }
    return note;
  }

  document.addEventListener("submit", function (event) {
    var form = event.target, id = form && form.getAttribute && form.getAttribute("data-loading-panel");
    if (!id) { return; }
    window.setTimeout(function () {
      var panel = document.getElementById(id);
      if (event.defaultPrevented || !panel) { return; }
      var note = noteFor(panel);
      every(function () {
        ask("/ai/queue", function (body) { note.textContent = body.waiting ? body.status : ""; });
      });
    }, 0);
  });

  function start() {
    var card = document.querySelector("[data-ask-pending]");
    if (card) { followPending(card); }
  }
  if (document.readyState === "loading") { document.addEventListener("DOMContentLoaded", start); } else { start(); }
})();
