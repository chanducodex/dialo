// My notes: saved as you type, a moment after you stop (one save at a time, in order), and when you leave the page.
// The status says "Unsaved changes", "Saving…", "Saved" or what went wrong; a dropped connection is retried, a refusal
// isn't. Save, and Ctrl S / ⌘S in the box, save at once. Without this file the Save button posts the form as before.
// Notes are private: the server saves only the signed-in person's own note.
(function () {
  "use strict";
  var form = document.querySelector("form[data-autosave]");
  if (!form || !window.fetch || !window.FormData) { return; }
  var box = form.querySelector("textarea"), label = form.querySelector("[data-autosave-status]");
  if (!box || !label) { return; }
  var WAIT_MS = 1200, RETRY_MS = 8000, KEEPALIVE_MAX = 60000;
  var isMac = /Mac|iPhone|iPad/.test(navigator.platform || navigator.userAgent || "");
  var saved = box.value, timer = 0, saving = null, controller = null, again = false, failed = false;
  var alert = document.createElement("span");          // only problems are read out, not every "Saved"
  alert.className = "sr-alert";
  alert.setAttribute("role", "alert");
  label.parentNode.insertBefore(alert, label.nextSibling);

  function show(text, tone) {
    label.textContent = text;
    if (tone === "busy" && window.DialoLoader) { label.insertBefore(window.DialoLoader.node("sm"), label.firstChild); }
    label.setAttribute("data-tone", tone || "");
    alert.textContent = tone === "err" ? text : "";
  }
  function dirty() { return box.value !== saved; }
  function later(ms) {
    window.clearTimeout(timer);
    timer = window.setTimeout(function () { save(false); }, ms);
  }

  function post(text, leaving) {
    var data = new FormData();
    data.set("body", text);
    controller = window.AbortController ? new AbortController() : null;
    return fetch(form.action, {
      method: "POST", body: data, credentials: "same-origin", signal: controller ? controller.signal : undefined,
      keepalive: !!leaving && text.length < KEEPALIVE_MAX / 4, headers: { "Accept": "application/json" }
    }).then(function (response) {
      if ((response.headers.get("content-type") || "").indexOf("application/json") === -1) {
        var ended = new Error("Not saved: your session ended. Copy your note, sign in again, then press Save.");
        ended.final = response.redirected;
        throw ended;
      }
      return response.json().then(function (answer) {
        if (response.ok) { return; }
        var refused = new Error("Not saved: " + (answer.error || "Dialo couldn't save it."));
        refused.final = response.status >= 400 && response.status < 500 && response.status !== 429 && response.status !== 408;
        throw refused;
      });
    });
  }

  function save(leaving) {
    window.clearTimeout(timer);
    if (saving) {
      if (!leaving) { again = true; return saving; }
      if (controller) { controller.abort(); }           // leaving: the newest text goes now, and goes last
    }
    if (!dirty()) {
      if (failed) { failed = false; }
      show("Saved", "ok");
      return Promise.resolve();
    }
    var sending = box.value;
    show("Saving…", "busy");
    var mine = saving = post(sending, leaving).then(function () {
      saved = sending;
      failed = false;
      if (dirty()) { show("Unsaved changes", "dirty"); } else { show("Saved", "ok"); }
    }).catch(function (error) {
      if (error && error.name === "AbortError") { return; }
      failed = true;
      if (error && error.final) {
        show(error.message + (/Save\.$/.test(error.message) ? "" : " Press Save to try again."), "err");
        return;
      }
      show(error && error.name !== "TypeError" && error.message ? error.message + " Retrying…"
                                                                : "Not saved: you seem to be offline. Retrying…", "err");
      later(RETRY_MS);
    }).then(function () {
      if (saving !== mine) { return; }
      saving = null;
      if (again) { again = false; if (dirty()) { later(0); } }
    });
    return saving;
  }

  box.addEventListener("input", function () {
    if (dirty()) { show("Unsaved changes", "dirty"); later(WAIT_MS); }
    else { window.clearTimeout(timer); failed = false; show("Saved", "ok"); }
  });
  box.addEventListener("keydown", function (event) {
    if ((isMac ? event.metaKey : event.ctrlKey) && !event.altKey && (event.key || "").toLowerCase() === "s") {
      event.preventDefault();
      save(false);
    }
  });
  form.addEventListener("submit", function (event) {        // Save: at once, without leaving the page
    if (event.submitter && event.submitter.hasAttribute("formaction")) {   // Improve with Dialo AI: the post carries
      window.clearTimeout(timer);                                         // the text, so nothing is left to save
      saved = box.value;
      return;
    }
    event.preventDefault();
    save(false);
  });
  document.addEventListener("visibilitychange", function () {
    if (document.visibilityState === "hidden" && dirty()) { save(true); }
  });
  window.addEventListener("pagehide", function () { if (dirty()) { save(true); } });
  window.addEventListener("beforeunload", function (event) {
    if (!dirty()) { return; }
    save(true);
    if (failed) { event.preventDefault(); event.returnValue = ""; }    // the last save failed: ask before leaving
  });
})();
