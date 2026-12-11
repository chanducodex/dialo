// Dialo by Atlas Systems: the behaviour pages need. No inline scripts anywhere, so the CSP can forbid them;
// every page still works without this file (it only adds comfort).
(function () {
  "use strict";
  var $ = function (selector, scope) { return Array.prototype.slice.call((scope || document).querySelectorAll(selector)); };

  // Dropdowns (<details class="drop">): close on outside click or Escape.
  document.addEventListener("click", function (event) {
    $("details.drop[open]").forEach(function (menu) { if (!menu.contains(event.target)) { menu.removeAttribute("open"); } });
  });
  document.addEventListener("keydown", function (event) {
    if (event.key === "Escape") { $("details.drop[open]").forEach(function (menu) { menu.removeAttribute("open"); }); }
  });

  // Light / dark switch.
  $("[data-theme-toggle]").forEach(function (button) {
    button.addEventListener("click", function () {
      var next = document.documentElement.getAttribute("data-theme") === "dark" ? "light" : "dark";
      document.documentElement.setAttribute("data-theme", next);
      try { localStorage.setItem("dialo-theme", next); } catch (e) { /* private mode: still switches */ }
    });
  });

  // Copy buttons: <button data-copy="element-id">. A tick and "Copied" for a moment, then the button as it was.
  function tick() {
    var svg = document.createElementNS("http://www.w3.org/2000/svg", "svg");
    var path = document.createElementNS("http://www.w3.org/2000/svg", "path");
    svg.setAttribute("viewBox", "0 0 24 24");
    svg.setAttribute("fill", "none");
    svg.setAttribute("stroke", "currentColor");
    svg.setAttribute("stroke-width", "2.5");
    svg.setAttribute("stroke-linecap", "round");
    svg.setAttribute("stroke-linejoin", "round");
    svg.setAttribute("aria-hidden", "true");
    svg.setAttribute("class", "lucide");
    path.setAttribute("d", "M20 6 9 17l-5-5");                 // Lucide "check"
    svg.appendChild(path);
    return svg;
  }
  $("[data-copy]").forEach(function (button) {
    var timer = null, before = null;
    button.addEventListener("click", function () {
      var source = document.getElementById(button.getAttribute("data-copy"));
      if (!source || !navigator.clipboard) { return; }
      var text = /^(INPUT|TEXTAREA)$/.test(source.tagName) ? source.value : source.innerText;
      navigator.clipboard.writeText(text).then(function () {
        if (!before) { before = Array.prototype.slice.call(button.childNodes); }
        window.clearTimeout(timer);
        button.replaceChildren(tick(), document.createTextNode("Copied"));
        button.setAttribute("data-copied", "true");
        timer = window.setTimeout(function () {
          button.replaceChildren.apply(button, before);
          before = null;
          button.removeAttribute("data-copied");
        }, 1800);
      });
    });
  });

  // Whole table rows open their meeting.
  $("tr[data-href]").forEach(function (row) {
    row.addEventListener("click", function (event) {
      if (event.target.closest("a, button, input, select, form")) { return; }
      window.location.href = row.getAttribute("data-href");
    });
  });

  // Filters apply as soon as a dropdown changes.
  $("form[data-autosubmit] select").forEach(function (select) {
    select.addEventListener("change", function () { select.form.submit(); });
  });

  // A box that scrolls sideways says so: data-more-left / data-more-right are set while there is more to see on that
  // side (the stylesheet fades that edge). frame.js uses it for wide tables too.
  function edgeHints(box) {
    function sync() {
      var room = box.scrollWidth - box.clientWidth;
      box.toggleAttribute("data-more-left", box.scrollLeft > 4);
      box.toggleAttribute("data-more-right", room - box.scrollLeft > 4);
    }
    box.addEventListener("scroll", sync, { passive: true });
    window.addEventListener("resize", sync);
    if (window.ResizeObserver) { new ResizeObserver(sync).observe(box); }
    sync();
    return sync;
  }
  window.dialoEdgeHints = edgeHints;

  // Tabs: <div class="tabs"><button data-tab="x"> ... <section data-panel="x">. The URL hash picks one.
  // A real tab list: each tab names its panel (aria-controls) and each panel its tab (aria-labelledby); only the chosen
  // tab is in the Tab order, and the arrow keys, Home and End move between them. The chosen tab is kept in view when
  // the row scrolls sideways.
  var tabs = $(".tabs button[data-tab]");
  function panelOf(name) {
    return $("[data-panel]").filter(function (panel) { return panel.getAttribute("data-panel") === name; })[0] || null;
  }
  function wireTabs() {
    tabs.forEach(function (t) {
      var name = t.getAttribute("data-tab"), panel = panelOf(name);
      t.setAttribute("role", "tab");
      t.id = t.id || "tab-" + name;
      if (t.parentElement) { t.parentElement.setAttribute("role", "tablist"); }
      if (!panel) { return; }
      panel.id = panel.id || "tabpanel-" + name;
      panel.setAttribute("role", "tabpanel");
      panel.setAttribute("aria-labelledby", t.id);
      t.setAttribute("aria-controls", panel.id);
    });
  }
  function reveal(tab) {
    var row = tab.parentElement;
    if (!row || row.scrollWidth <= row.clientWidth) { return; }
    var left = tab.offsetLeft - (row.clientWidth - tab.offsetWidth) / 2;
    row.scrollTo({ left: Math.max(0, left), behavior: window.matchMedia("(prefers-reduced-motion: reduce)").matches ? "auto" : "smooth" });
  }
  function showTab(name) {
    if (!tabs.some(function (t) { return t.getAttribute("data-tab") === name; })) { return false; }
    tabs.forEach(function (t) {
      var on = t.getAttribute("data-tab") === name;
      t.setAttribute("aria-selected", on ? "true" : "false");
      t.setAttribute("tabindex", on ? "0" : "-1");
      if (on) { reveal(t); }
    });
    $("[data-panel]").forEach(function (panel) { panel.hidden = panel.getAttribute("data-panel") !== name; });
    return true;
  }
  if (tabs.length) {
    wireTabs();
    tabs.forEach(function (t, at) {
      t.addEventListener("click", function () {
        showTab(t.getAttribute("data-tab"));
        history.replaceState(null, "", "#" + t.getAttribute("data-tab"));
      });
      t.addEventListener("keydown", function (event) {
        var to = event.key === "ArrowRight" ? (at + 1) % tabs.length : event.key === "ArrowLeft" ? (at - 1 + tabs.length) % tabs.length
          : event.key === "Home" ? 0 : event.key === "End" ? tabs.length - 1 : -1;
        if (to < 0 || event.altKey || event.ctrlKey || event.metaKey) { return; }
        event.preventDefault();
        tabs[to].focus();
        tabs[to].click();
      });
    });
    var wanted = (window.location.hash || "").slice(1);
    var first = tabs.filter(function (t) { return t.hasAttribute("data-tab-default"); })[0] || tabs[0];   // e.g. a live call's transcript
    if (!showTab(wanted)) { showTab(first.getAttribute("data-tab")); }
    window.addEventListener("hashchange", function () { showTab((window.location.hash || "").slice(1)); });
    $(".tabs").forEach(edgeHints);
  }

  // Transcript: play from a line, search, and show one speaker.
  var player = document.getElementById("player");
  function seekTo(el) {
    if (!player) { return; }
    player.currentTime = parseFloat(el.getAttribute("data-seek")) || 0;
    player.play();
  }
  // Transcript lines and the Who talked timeline. Delegated, so parts that update in place keep working.
  function seekTarget(event) { return event.target && event.target.closest ? event.target.closest("[data-seek]") : null; }
  document.addEventListener("click", function (event) { var el = seekTarget(event); if (el) { seekTo(el); } });
  document.addEventListener("keydown", function (event) {
    var el = seekTarget(event);
    if (el && (event.key === "Enter" || event.key === " ")) { event.preventDefault(); seekTo(el); }
  });

  // While the recording plays: move the timeline's playhead and mark the transcript line being said.
  var lanes, head, marks, current = null;
  var follow = document.getElementById("transcript-follow");
  function indexTranscript() {             // again whenever a part of the page is updated in place
    lanes = document.querySelector("[data-total-ms]");
    head = document.querySelector("[data-playhead]");
    marks = $(".seg").map(function (seg) {
      var when = seg.querySelector(".when[data-seek]");
      return { seg: seg, at: when ? parseFloat(when.getAttribute("data-seek")) || 0 : null };
    }).filter(function (m) { return m.at !== null; });
    current = null;
  }
  indexTranscript();
  function onTime() {
    var t = player.currentTime || 0;
    if (lanes && head) {
      var total = parseFloat(lanes.getAttribute("data-total-ms")) || 0;
      var first = lanes.querySelector(".lane");
      if (total > 0 && first) {
        var box = lanes.getBoundingClientRect(), lane = first.getBoundingClientRect();
        var pct = Math.min(1, Math.max(0, (t * 1000) / total));
        head.style.left = (lane.left - box.left + pct * lane.width) + "px";
        head.hidden = false;
      }
    }
    var now = null;
    marks.forEach(function (m) { if (m.at <= t + 0.25 && !m.seg.hidden) { now = m.seg; } });
    if (now !== current) {
      if (current) { current.classList.remove("now"); }
      if (now) {
        now.classList.add("now");
        // Scroll the transcript box only, never the page: the player stays where the person put it.
        var box = now.closest(".follow-box");
        if (follow && follow.checked && !player.paused && box && box.offsetParent !== null) {
          box.scrollTo({ top: Math.max(0, now.offsetTop - box.clientHeight / 3), behavior: "smooth" });
        }
      }
      current = now;
    }
  }
  if (player) {
    player.addEventListener("timeupdate", onTime);
    player.addEventListener("seeked", onTime);
  }

  // A link to a moment (?t=SECONDS, from transcript search) starts the recording there once it can seek.
  var startAt = parseFloat(new URLSearchParams(window.location.search).get("t"));
  if (player && startAt >= 0) {
    var jumpToStart = function () { player.currentTime = startAt; };
    if (player.readyState >= 1) { jumpToStart(); } else { player.addEventListener("loadedmetadata", jumpToStart, { once: true }); }
  }

  // Clips: "Start here" / "End here" copy the player's position into the clip form (the server cuts the clip).
  $("[data-clip-mark]").forEach(function (button) {
    button.addEventListener("click", function () {
      var input = document.querySelector('[data-clip-input="' + button.getAttribute("data-clip-mark") + '"]');
      if (player && input) { input.value = (Math.round((player.currentTime || 0) * 10) / 10).toFixed(1); }
    });
  });
  var search = document.getElementById("transcript-search"), speaker = document.getElementById("transcript-speaker");
  var counter = document.getElementById("transcript-count");
  function filterTranscript() {
    var words = (search && search.value || "").trim().toLowerCase(), who = speaker ? speaker.value : "", shown = 0;
    $(".seg").forEach(function (seg) {
      var text = seg.getAttribute("data-text") || "";
      var match = (!who || seg.getAttribute("data-speaker") === who) && (!words || text.indexOf(words) !== -1);
      seg.hidden = !match;
      if (match) { shown += 1; }
    });
    if (counter) { counter.textContent = words || who ? shown + " match" + (shown === 1 ? "" : "es") : ""; }
  }
  if (search) { search.addEventListener("input", filterTranscript); }
  if (speaker) { speaker.addEventListener("change", filterTranscript); }
  // New lines from the live updates: find them for the player, and keep the person's search and speaker filter
  document.addEventListener("dialo:live-updated", function () {
    indexTranscript();
    if ((search && search.value) || (speaker && speaker.value)) { filterTranscript(); }
  });
})();
