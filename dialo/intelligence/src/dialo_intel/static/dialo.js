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

  // Copy buttons: <button data-copy="element-id">.
  $("[data-copy]").forEach(function (button) {
    button.addEventListener("click", function () {
      var source = document.getElementById(button.getAttribute("data-copy"));
      if (!source || !navigator.clipboard) { return; }
      navigator.clipboard.writeText(source.innerText).then(function () { button.textContent = "Copied"; });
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

  // Tabs: <div class="tabs"><button data-tab="x"> ... <section data-panel="x">. The URL hash picks one.
  var tabs = $(".tabs button[data-tab]");
  function showTab(name) {
    if (!tabs.some(function (t) { return t.getAttribute("data-tab") === name; })) { return false; }
    tabs.forEach(function (t) { t.setAttribute("aria-selected", t.getAttribute("data-tab") === name ? "true" : "false"); });
    $("[data-panel]").forEach(function (panel) { panel.hidden = panel.getAttribute("data-panel") !== name; });
    return true;
  }
  if (tabs.length) {
    tabs.forEach(function (t) {
      t.addEventListener("click", function () {
        showTab(t.getAttribute("data-tab"));
        history.replaceState(null, "", "#" + t.getAttribute("data-tab"));
      });
    });
    var wanted = (window.location.hash || "").slice(1);
    if (!showTab(wanted)) { showTab(tabs[0].getAttribute("data-tab")); }
    window.addEventListener("hashchange", function () { showTab((window.location.hash || "").slice(1)); });
  }

  // Transcript: play from a line, search, and show one speaker.
  var player = document.getElementById("player");
  $("[data-seek]").forEach(function (button) {     // transcript lines and the Who talked timeline
    button.addEventListener("click", function () {
      if (!player) { return; }
      player.currentTime = parseFloat(button.getAttribute("data-seek")) || 0;
      player.play();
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
})();
