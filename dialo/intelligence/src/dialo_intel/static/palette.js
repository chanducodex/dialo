// Dialo by Atlas Systems: the ⌘K / Ctrl+K command palette and keyboard shortcuts.
// Searches the menu pages, recent meetings and accounts (GET /palette/items), and runs actions.
// Everything shown is set with textContent, never as HTML. No key is taken while someone is typing.
(function () {
  "use strict";
  var palette = document.getElementById("palette");
  if (!palette || typeof palette.showModal !== "function") { return; }
  var input = document.getElementById("palette-input");
  var list = document.getElementById("palette-list");
  var shortcuts = document.getElementById("shortcuts");
  var isMac = /Mac|iPhone|iPad/.test(navigator.platform || navigator.userAgent || "");
  var remote = null, loading = false, results = [], active = 0, pendingG = 0;

  // ---- labels and the side menu -------------------------------------------------------------------
  Array.prototype.forEach.call(document.querySelectorAll("[data-kbd-mod]"), function (k) { k.textContent = isMac ? "⌘K" : "Ctrl K"; });
  Array.prototype.forEach.call(document.querySelectorAll("[data-kbd-mod-b]"), function (k) { k.textContent = isMac ? "⌘B" : "Ctrl B"; });
  // The icons-only side menu is a class on <html>: theme.js applies the saved choice before the first paint
  var root = document.documentElement;
  function isCollapsed() { return root.classList.contains("side-collapsed"); }
  function setSide(collapsed) {
    root.classList.toggle("side-collapsed", collapsed);
    if (typeof syncToggle === "function") { syncToggle(); }
    try { localStorage.setItem("dialo-side", collapsed ? "collapsed" : "open"); } catch (e) { /* private mode */ }
  }
  // The Collapse button at the foot of the side menu does what Ctrl/Cmd+B does
  function syncToggle() {
    var collapsed = isCollapsed();
    Array.prototype.forEach.call(document.querySelectorAll("[data-side-toggle]"), function (b) {
      b.setAttribute("aria-expanded", collapsed ? "false" : "true");
      b.setAttribute("aria-label", collapsed ? "Expand the side menu" : "Collapse the side menu");
      b.title = (collapsed ? "Expand" : "Collapse") + " the side menu (" + (isMac ? "⌘B" : "Ctrl B") + ")";
    });
  }
  Array.prototype.forEach.call(document.querySelectorAll("[data-side-toggle]"), function (b) {
    b.addEventListener("click", function () { setSide(!isCollapsed()); });
  });
  syncToggle();

  // ---- what can be found ----------------------------------------------------------------------------
  // The side menu's pages (the "More" group included), then the settings pages and the others the menu doesn't
  // list (the <template id="palette-pages"> in the frame), each page once.
  function pages() {
    var seen = {}, found = [];
    function add(a, group, hint) {
      var href = a.getAttribute("href"), label = (a.textContent || "").trim();
      if (!href || seen[href]) { return; }
      seen[href] = true;
      found.push({ group: group, label: label, hint: hint, href: href });
    }
    Array.prototype.forEach.call(document.querySelectorAll(".side nav a[href]"), function (a) { add(a, "Pages", ""); });
    var extra = document.getElementById("palette-pages");
    if (extra && extra.content) {
      Array.prototype.forEach.call(extra.content.querySelectorAll("a[href]"), function (a) {
        var group = a.getAttribute("data-group") || "Pages";
        add(a, group, group === "Settings" ? "Settings" : "");
      });
    }
    return found;
  }
  function focusJoin() {
    var onMeetings = document.querySelector('form[action="/join"] input[name="meeting_url"]');
    var quick = document.querySelector("details.quickjoin");
    if (quick) { quick.setAttribute("open", ""); }
    var box = (quick && quick.querySelector('input[name="meeting_url"]')) || onMeetings;
    if (box) { box.focus(); } else { window.location.href = "/"; }
  }
  function actions(text) {
    var q = text.trim(), found = [
      { group: "Actions", label: "Send notetaker to a meeting", hint: "Paste a Teams, Meet, Zoom or Jitsi link", run: focusJoin },
      { group: "Actions", label: "Plan a meeting", hint: "A call that isn't in your calendar", href: "/plan" },
      { group: "Actions", label: "New chat", hint: "Ask Dialo, with memory", href: "/chat" },
      { group: "Actions", label: "Switch light or dark", hint: "Theme", run: function () {
        var toggle = document.querySelector("[data-theme-toggle]"); if (toggle) { toggle.click(); } } }
    ];
    if (q) {
      found.unshift({ group: "Actions", label: "Ask Dialo AI: " + q, hint: "Across every meeting you can see", href: "/ask?q=" + encodeURIComponent(q), always: true });
      found.unshift({ group: "Actions", label: "Search transcripts for “" + q + "”", hint: "What was said", href: "/search?q=" + encodeURIComponent(q), always: true });
    }
    return found;
  }
  function fromServer() {
    if (!remote) { return []; }
    var meetings = (remote.meetings || []).map(function (m) {
      var when = m.when ? new Date(m.when) : null;
      return { group: "Meetings", label: String(m.title || "Meeting"),
               hint: (when ? when.toLocaleDateString(undefined, { day: "numeric", month: "short", year: "numeric" }) : "") + (m.platform ? " · " + m.platform : ""),
               href: "/meetings/" + encodeURIComponent(m.id) };
    });
    var accounts = (remote.accounts || []).map(function (a) {
      return { group: "Accounts", label: String(a.name || a.domain), hint: String(a.domain || ""), href: "/accounts/" + encodeURIComponent(a.domain) };
    });
    return meetings.concat(accounts);
  }
  function load() {
    if (remote || loading) { return; }
    loading = true;
    fetch("/palette/items", { credentials: "same-origin", headers: { "Accept": "application/json" } })
      .then(function (r) { return r.ok ? r.json() : { meetings: [], accounts: [] }; })
      .catch(function () { return { meetings: [], accounts: [] }; })
      .then(function (data) { remote = data; loading = false; render(); });
  }

  // ---- matching and drawing ---------------------------------------------------------------------------
  function matches(item, words) {
    if (item.always) { return true; }
    var text = (item.label + " " + item.hint + " " + item.group).toLowerCase();
    return words.every(function (w) { return text.indexOf(w) !== -1; });
  }
  // Each group shows once. A name that starts with what was typed comes first, its group with it: typing "system
  // health" then Enter opens System health, while a query that names nothing keeps "Search transcripts" and
  // "Ask Dialo AI" on top.
  function ranked(found, text) {
    var q = text.trim().toLowerCase(), first = {}, best = {};
    var rows = found.map(function (item, index) {
      var score = q && !item.always && item.label.toLowerCase().indexOf(q) === 0 ? 0 : 1;
      if (first[item.group] === undefined) { first[item.group] = index; }
      best[item.group] = Math.min(best[item.group] === undefined ? 1 : best[item.group], score);
      return { item: item, index: index, score: score };
    });
    rows.sort(function (a, b) {
      return (best[a.item.group] - best[b.item.group]) || (first[a.item.group] - first[b.item.group])
        || (a.score - b.score) || (a.index - b.index);
    });
    return rows.map(function (row) { return row.item; });
  }
  // Each result starts with its group's icon (Lucide, from the <template id="palette-icons"> base.html draws)
  var icons = document.getElementById("palette-icons");
  function iconFor(group) {
    var holder = icons && icons.content ? icons.content.querySelector('[data-group="' + group + '"]') : null;
    var svg = holder && holder.firstElementChild ? holder.firstElementChild.cloneNode(true) : null;
    if (svg) { svg.setAttribute("class", "lucide palette-icon"); }
    return svg;
  }
  function render() {
    var text = input.value, words = text.toLowerCase().split(/\s+/).filter(Boolean);
    var pool = actions(text).concat(pages(), fromServer());
    results = ranked(pool.filter(function (item) { return matches(item, words); }), text).slice(0, 40);
    active = Math.min(active, Math.max(results.length - 1, 0));
    while (list.firstChild) { list.removeChild(list.firstChild); }
    var lastGroup = "";
    results.forEach(function (item, index) {
      if (item.group !== lastGroup) {
        var head = document.createElement("li");
        head.className = "palette-group"; head.setAttribute("role", "presentation"); head.textContent = item.group;
        list.appendChild(head); lastGroup = item.group;
      }
      var li = document.createElement("li");
      li.id = "palette-item-" + index; li.setAttribute("role", "option");
      li.setAttribute("aria-selected", index === active ? "true" : "false");
      var glyph = iconFor(item.group);
      if (glyph) { li.appendChild(glyph); }
      var label = document.createElement("span"); label.className = "palette-label"; label.textContent = item.label;
      li.appendChild(label);
      if (item.hint) { var hint = document.createElement("span"); hint.className = "palette-hint"; hint.textContent = item.hint; li.appendChild(hint); }
      li.addEventListener("mousedown", function (event) { event.preventDefault(); choose(index); });
      li.addEventListener("mousemove", function () { if (active !== index) { active = index; mark(); } });
      list.appendChild(li);
    });
    if (loading) {                  // meetings and accounts are on their way: the Dialo loader where they will appear
      var wait = document.createElement("li");
      wait.className = "palette-loading"; wait.setAttribute("role", "presentation");
      if (window.DialoLoader) { wait.appendChild(window.DialoLoader.node("md", "Loading meetings and accounts…", true)); }
      list.appendChild(wait);
    } else if (!results.length) {
      var none = document.createElement("li");
      none.className = "palette-empty"; none.setAttribute("role", "presentation");
      none.textContent = "Nothing matches. Press Enter on “Ask Dialo AI” to ask instead.";
      list.appendChild(none);
    }
    list.setAttribute("aria-busy", loading ? "true" : "false");
    mark();
  }
  function mark() {
    Array.prototype.forEach.call(list.querySelectorAll('[role="option"]'), function (li) {
      li.setAttribute("aria-selected", li.id === "palette-item-" + active ? "true" : "false");
    });
    var current = document.getElementById("palette-item-" + active);
    if (current) { input.setAttribute("aria-activedescendant", current.id); current.scrollIntoView({ block: "nearest" }); }
    else { input.removeAttribute("aria-activedescendant"); }
  }
  function choose(index) {
    var item = results[index];
    if (!item) { return; }
    palette.close();
    if (item.run) { item.run(); } else if (item.href) { window.location.href = item.href; }
  }
  function openPalette() {
    if (palette.open) { return; }
    if (shortcuts && shortcuts.open) { shortcuts.close(); }
    input.value = ""; active = 0;
    palette.showModal(); input.focus(); load(); render();     // load first: its placeholders show at once
  }

  input.addEventListener("input", function () { active = 0; render(); });
  input.addEventListener("keydown", function (event) {
    if (event.key === "ArrowDown") { event.preventDefault(); if (results.length) { active = (active + 1) % results.length; mark(); } }
    else if (event.key === "ArrowUp") { event.preventDefault(); if (results.length) { active = (active - 1 + results.length) % results.length; mark(); } }
    else if (event.key === "Enter") { event.preventDefault(); choose(active); }
    else if (event.key === "Tab") { event.preventDefault(); }          // focus stays in the search box
  });
  palette.addEventListener("click", function (event) { if (event.target === palette) { palette.close(); } });
  Array.prototype.forEach.call(document.querySelectorAll("[data-palette-open]"), function (button) {
    button.addEventListener("click", openPalette);
  });
  // "Keyboard shortcuts" in the account menu shows the list "?" shows
  Array.prototype.forEach.call(document.querySelectorAll("[data-shortcuts-open]"), function (button) {
    button.addEventListener("click", function () {
      var menu = button.closest("details");
      if (menu) {
        menu.removeAttribute("open");
        var summary = menu.querySelector("summary");
        if (summary) { summary.focus(); }                      // so focus comes back to the account menu after
      }
      if (shortcuts && !shortcuts.open) { shortcuts.showModal(); }
    });
  });

  // ---- shortcuts ------------------------------------------------------------------------------------
  function typing(target) {
    if (!target || !target.closest) { return false; }
    return Boolean(target.closest('input, textarea, select, [contenteditable=""], [contenteditable="true"]'));
  }
  function pageSearch() {
    return document.querySelector('main input[type="search"], main input[name="q"], main textarea[name="question"]');
  }
  document.addEventListener("keydown", function (event) {
    var mod = isMac ? event.metaKey : event.ctrlKey, key = (event.key || "").toLowerCase();
    if (mod && !event.altKey && key === "k") { event.preventDefault(); if (palette.open) { palette.close(); } else { openPalette(); } return; }
    if (typing(event.target) || palette.open || (shortcuts && shortcuts.open)) { return; }
    if (mod && !event.altKey && key === "b") { event.preventDefault(); setSide(!isCollapsed()); return; }
    if (event.metaKey || event.ctrlKey || event.altKey) { return; }
    // "?" is Shift+/ on most layouts; some keyboards and tools report it as "/" with Shift held
    if (event.key === "?" || (event.key === "/" && event.shiftKey)) {
      event.preventDefault(); if (shortcuts) { shortcuts.showModal(); } return;
    }
    if (event.key === "/") { var box = pageSearch(); if (box) { event.preventDefault(); box.focus(); } return; }
    if (key === "g") { pendingG = Date.now(); return; }
    if (pendingG && Date.now() - pendingG < 1200) {
      var to = { h: "/home", m: "/", c: "/chat", s: "/settings" }[key];
      pendingG = 0;
      if (to) { event.preventDefault(); window.location.href = to; }
    }
  });

  // ---- /ask?q= and /chat?q= arrive with the question already typed -----------------------------------
  var path = window.location.pathname, wanted = new URLSearchParams(window.location.search).get("q");
  if (wanted && (path === "/ask" || path === "/chat")) {
    var question = document.querySelector('main textarea[name="question"], main input[name="question"]');
    if (question && !question.value) { question.value = wanted.slice(0, 2000); question.focus(); }
  }
})();
