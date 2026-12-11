// Live pages (a meeting while it is recorded or analysed, and Live notetakers) update in place. Dialo fetches the
// same page again and swaps only the parts marked data-live-region, so the open tab, the scroll position, a playing
// recording and anything being typed are left alone. When the page's state changes (the meeting ended, the
// recording or the notes arrived) its layout changes, so it is redrawn once: straight away when the person isn't
// typing, playing the recording or using a menu, otherwise when they press "Show it" or stop.
(function () {
  "use strict";
  var marker = document.querySelector("[data-live-state]");
  if (!marker || !marker.hasAttribute("data-live-poll") || !window.fetch || !window.DOMParser) { return; }
  var every = Math.max(5, parseInt(marker.getAttribute("data-live-poll"), 10) || 10) * 1000;
  var state = marker.getAttribute("data-live-state") || "";
  var MAX_DELAY = 120000, failures = 0, timer = null, redrawWanted = false, stopped = false, inflight = false;
  var upcoming = "";

  function each(selector, root, fn) { Array.prototype.forEach.call((root || document).querySelectorAll(selector), fn); }

  // The person is in the middle of something a redraw would undo.
  function occupied() {
    var el = document.activeElement;
    if (el && el !== document.body) {
      if (el.tagName === "TEXTAREA" || el.tagName === "SELECT" || el.isContentEditable) { return true; }
      if (el.tagName === "INPUT" && !/^(button|submit|reset|checkbox|radio)$/i.test(el.type || "")) { return true; }
    }
    if (document.querySelector("details.drop[open], dialog[open]")) { return true; }
    var player = document.getElementById("player");
    if (player && !player.paused && !player.ended) { return true; }
    var typed = false;
    each("textarea, input[type=text], input[type=search], input[type=number], input:not([type])", null, function (f) {
      if (f.value && f.value !== f.defaultValue) { typed = true; }
    });
    return typed;
  }

  // One notice at a time, tagged with its kind: "error" (can't reach Dialo), "redraw" (Show it) or "stopped".
  function notice(text, action, kind) {
    var bar = document.getElementById("live-notice");
    if (!bar) {
      bar = document.createElement("div");
      bar.id = "live-notice";
      bar.className = "banner live-notice";
      bar.setAttribute("role", "status");
      bar.style.display = "flex";
      bar.style.alignItems = "center";
      bar.style.flexWrap = "wrap";
      bar.style.gap = "6px";
      var main = document.querySelector("main") || document.body;
      main.insertBefore(bar, main.firstChild);
    }
    bar.setAttribute("data-kind", kind || "info");
    bar.textContent = text;
    if (action) {
      var button = document.createElement("button");
      button.type = "button";
      button.className = "btn small";
      button.textContent = action.label;
      button.style.marginLeft = "10px";
      button.addEventListener("click", action.run);
      bar.appendChild(button);
    }
  }

  // Redraw the page at its own address: the #tab stays (so the same tab opens), a one-off message in the query does not.
  function redraw() {
    stopped = true;
    if (window.location.search) { history.replaceState(history.state, "", window.location.pathname + window.location.hash); }
    window.location.reload();
  }

  function stop(text) {
    stopped = true;
    if (timer) { clearTimeout(timer); timer = null; }
    document.dispatchEvent(new CustomEvent("dialo:live-stopped"));          // the real-time stream closes too
    if (text) { notice(text, { label: "Reload", run: function () { window.location.reload(); } }, "stopped"); }
  }

  // What the person set inside a part, so a swap keeps it: open details, chosen options, ticks and scroll. A part
  // scrolled to its end stays at its end, so a live transcript keeps showing the newest lines.
  function remember(region) {
    var kept = { open: [], values: {}, scroll: region.scrollTop, self: region.tagName === "SELECT" ? region.value : null,
                 atEnd: region.scrollHeight - region.scrollTop - region.clientHeight < 80 };
    each("details", region, function (d) { kept.open.push(d.open); });
    each("select[id], input[type=checkbox][id]", region, function (f) { kept.values[f.id] = f.type === "checkbox" ? f.checked : f.value; });
    return kept;
  }

  function restore(region, kept) {
    each("details", region, function (d, i) { if (kept.open[i]) { d.open = true; } });
    each("select[id], input[type=checkbox][id]", region, function (f) {
      if (!Object.prototype.hasOwnProperty.call(kept.values, f.id)) { return; }
      if (f.type === "checkbox") { f.checked = kept.values[f.id]; } else { f.value = kept.values[f.id]; }
    });
    if (kept.self !== null) {
      region.value = kept.self;
      if (region.value !== kept.self) { region.value = ""; }        // that choice is gone: show everyone
    }
    region.scrollTop = kept.atEnd ? region.scrollHeight : kept.scroll;
  }

  function swap(fresh) {
    var changed = [], streaming = document.body.getAttribute("data-live-stream") === "on";
    each("[data-live-region]", null, function (old) {
      if (streaming && old.hasAttribute("data-live-streamed")) { return; }      // the real-time stream owns it
      var name = old.getAttribute("data-live-region");
      var next = fresh.querySelector('[data-live-region="' + name.replace(/[^\w-]/g, "") + '"]');
      if (!next || next.innerHTML === old.innerHTML) { return; }
      var active = document.activeElement;
      if (active && active !== document.body && active !== old && old.contains(active)) { return; }  // never under the cursor
      var kept = remember(old);
      old.innerHTML = next.innerHTML;          // Dialo's own page, rendered and escaped by the server
      restore(old, kept);
      changed.push(name);
    });
    if (changed.length) {
      document.dispatchEvent(new CustomEvent("dialo:live-updated", { detail: { regions: changed, source: "poll" } }));
    }
  }

  function schedule(delay) {
    if (stopped || timer) { return; }
    timer = setTimeout(function () { timer = null; redrawWanted ? tryRedraw() : poll(); }, delay);
  }

  // What changed, in words: the state is "phase|analysing|analysed at|recording|failed|source".
  function describe(before, after) {
    var a = before.split("|"), b = after.split("|");
    if (a[0] === "live" && b[0] !== "live") { return "The meeting has ended."; }
    if (b[2] && b[2] !== a[2]) { return "Dialo's notes are ready."; }
    if (b[3] && b[3] !== a[3]) { return "The recording is ready."; }
    if (b[4] && !a[4]) { return "The analysis didn't finish."; }
    return "This meeting has an update.";
  }

  function tryRedraw() {
    if (!occupied()) { redraw(); return; }
    var bar = document.getElementById("live-notice");
    if (!bar || bar.getAttribute("data-kind") !== "redraw") {
      notice(describe(state, upcoming) + " Your unsaved text is kept until you show it.", { label: "Show it", run: redraw },
             "redraw");
    }
    schedule(2000);
  }

  function signedOut(response) {
    if (response.status === 401) { return true; }
    try { return new URL(response.url, window.location.href).pathname === "/login"; } catch (e) { return false; }
  }

  // While the real-time transcript streams, each check asks the page's small state answer (data-live-sig-url) and
  // fetches the page itself only when that differs from what the page was drawn with (data-live-sig).
  var sig = marker.getAttribute("data-live-sig") || "", sigUrl = marker.getAttribute("data-live-sig-url") || "";
  if (!/^\/meetings\/\d+\/live\/state$/.test(sigUrl)) { sigUrl = ""; }

  function poll() {
    if (stopped || inflight) { return; }
    if (document.hidden) { return; }                      // picked up again when the tab is shown
    if (!sigUrl || !sig || document.body.getAttribute("data-live-stream") !== "on") { pollPage(); return; }
    inflight = true;
    fetch(sigUrl, { credentials: "same-origin", cache: "no-store", headers: { Accept: "application/json" } })
      .then(function (response) {
        if (signedOut(response)) { stop("You've been signed out. Sign in again to keep this page up to date."); return null; }
        if (response.status === 403 || response.status === 404) { stop("This page is no longer available to you."); return null; }
        if (!response.ok) { throw new Error("HTTP " + response.status); }
        return response.json();
      })
      .then(function (answer) {
        inflight = false;
        if (answer === null || stopped) { return; }
        if (answer && answer.sig === sig) { failures = 0; schedule(every); return; }
        pollPage();
      })
      .catch(function () { inflight = false; pollPage(); });          // the full page has its own retries
  }

  function pollPage() {
    if (stopped || inflight) { return; }
    inflight = true;
    fetch(window.location.pathname, { credentials: "same-origin", cache: "no-store", headers: { Accept: "text/html" } })
      .then(function (response) {
        if (signedOut(response)) { stop("You've been signed out. Sign in again to keep this page up to date."); return null; }
        if (response.status === 403 || response.status === 404) { stop("This page is no longer available to you."); return null; }
        if (!response.ok) { throw new Error("HTTP " + response.status); }
        return response.text();
      })
      .then(function (html) {
        if (html === null || stopped) { return; }
        failures = 0;
        var fresh = new DOMParser().parseFromString(html, "text/html");
        var next = fresh.querySelector("[data-live-state]");
        if (!next) { stop("This page stopped updating. Reload it to see the latest."); return; }
        if (next.getAttribute("data-live-state") !== state) {
          upcoming = next.getAttribute("data-live-state") || "";
          redrawWanted = true;
          tryRedraw();
          return;
        }
        swap(fresh);
        sig = next.getAttribute("data-live-sig") || sig;
        if (!next.hasAttribute("data-live-poll")) { stopped = true; return; }     // nothing left that changes
        schedule(every);
      })
      .catch(function () {
        failures += 1;
        if (failures === 3) { notice("Can't reach Dialo right now. This page keeps trying.", null, "error"); }
        schedule(Math.min(every * Math.pow(2, failures), MAX_DELAY));
      })
      .then(function () {
        inflight = false;
        if (failures === 0) {
          var bar = document.getElementById("live-notice");
          if (bar && bar.getAttribute("data-kind") === "error") { bar.parentNode.removeChild(bar); }
        }
      });
  }

  document.addEventListener("visibilitychange", function () {
    if (!document.hidden && !stopped && !timer) { redrawWanted ? tryRedraw() : poll(); }
  });
  // The real-time stream reports a status change (the meeting ended, the notetaker got in): look now, not in 10 s.
  document.addEventListener("dialo:live-status", function () {
    if (stopped || redrawWanted) { return; }
    if (timer) { clearTimeout(timer); timer = null; }
    poll();
  });
  schedule(every);
})();

// "Still to cover" on the live notes: ticking, hiding or showing a topic posts the form and puts the answer (the
// refreshed list) back inside the card, so the page doesn't reload and the reader stays exactly where they are.
// Without script the same forms post normally and the page comes back at the notes.
(function () {
  "use strict";
  if (!window.fetch || !window.DOMParser || !window.FormData) { return; }
  var busy = false;

  function failed(cover) {
    var note = cover.querySelector(".ln-cover-error");
    if (!note) {
      note = document.createElement("p");
      note.className = "muted small ln-cover-error";
      note.setAttribute("role", "status");
      cover.appendChild(note);
    }
    note.textContent = "Couldn't save that. Try again.";
  }

  function show(html, topic, id) {
    var cover = document.getElementById(id);
    var fresh = new DOMParser().parseFromString(html, "text/html").getElementById(id);
    if (!cover || !fresh) { return; }
    var open = cover.querySelector("details.ln-hidden");
    var wasOpen = !!(open && open.open);
    cover.innerHTML = fresh.innerHTML;          // Dialo's own list, rendered and escaped by the server
    var again = cover.querySelector("details.ln-hidden");
    if (again && wasOpen) { again.open = true; }
    var item = cover.querySelector('[data-topic="' + topic.replace(/[^\w-]/g, "") + '"] button');
    var next = item || cover.querySelector("button");
    if (next && next.focus) { next.focus({ preventScroll: true }); }          // keyboard users keep their place
  }

  document.addEventListener("submit", function (event) {
    var form = event.target;
    if (!form.hasAttribute || !form.hasAttribute("data-checklist") || busy) { return; }
    event.preventDefault();
    var data = new FormData(form), button = event.submitter;
    if (button && button.name) { data.append(button.name, button.value); }
    var topic = String(data.get("topic") || "");
    var box = form.closest("#ln-agenda, #ln-cover"), id = box ? box.id : "ln-cover";   // the agenda or Still to cover
    var cover = document.getElementById(id);
    busy = true;
    if (button) { button.disabled = true; }
    fetch(form.getAttribute("action"), {
      method: "POST", body: new URLSearchParams(data), credentials: "same-origin",
      headers: { "X-Requested-With": "fetch", Accept: "text/html" }
    }).then(function (response) {
      if (!response.ok) { throw new Error("HTTP " + response.status); }
      return response.text();
    }).then(function (html) { show(html, topic, id); })
      .catch(function () {
        if (button) { button.disabled = false; }
        if (cover) { failed(cover); }
      })
      .then(function () { busy = false; });
  });
}());
