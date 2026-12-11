/* The frame on small screens: below 860 px the side menu is a drawer. The menu button opens it; Esc, the backdrop,
   the close button or following a link closes it. Focus moves into the drawer, stays in it while it is open (the
   page behind is inert), and returns to the menu button. Wide tables get a scroll box so the page itself never
   scrolls sideways. On a phone a table with three or more columns turns into one card per row (each value under its
   column's name) and a filter stack folds behind one "Filters" button. Also: the side menu's "More" group, and links
   that open a folded section. */
(function () {
  "use strict";

  var NARROW = "(max-width: 860px)";

  function wrapTables() {
    var tables = document.querySelectorAll("main table");
    Array.prototype.forEach.call(tables, function (table) {
      var parent = table.parentElement;
      if (!parent || parent.classList.contains("table-scroll") || table.closest(".talk-rows")) { return; }
      if (table.classList.contains("talk-rows")) { return; }
      var box = document.createElement("div");
      box.className = "table-scroll";
      parent.insertBefore(box, table);
      box.appendChild(table);
    });
    stackTables();
    markFits();
  }

  // A table with three or more columns reads as cards on a phone: the stylesheet shows each row as a card and each cell
  // under its column's name (data-label, taken from the header row). The roles keep the table a table for a screen
  // reader, whatever the stylesheet does with the boxes. Tables with merged cells, the speaker timeline and the heat map
  // keep their layout; data-no-stack keeps any other.
  function stackTables() {
    Array.prototype.forEach.call(document.querySelectorAll("main table"), function (table) {
      if (table.classList.contains("stack") || table.matches(".talk-rows, .heat, [data-no-stack]") || table.querySelector("table")) { return; }
      var rows = Array.prototype.slice.call(table.rows), merged = false, columns = 0, head = null;
      rows.forEach(function (row) {
        var cells = Array.prototype.slice.call(row.cells);
        columns = Math.max(columns, cells.length);
        if (cells.some(function (cell) { return cell.colSpan > 1 || cell.rowSpan > 1; })) { merged = true; }
        if (!head && cells.length && cells.every(function (cell) { return cell.tagName === "TH"; })) { head = row; }
      });
      if (columns < 3 || merged) { return; }
      var names = head ? Array.prototype.map.call(head.cells, function (cell) { return cell.textContent.replace(/\s+/g, " ").trim(); }) : [];
      table.classList.add("stack");
      table.setAttribute("role", "table");
      Array.prototype.forEach.call(table.children, function (part) {
        if (/^(THEAD|TBODY|TFOOT)$/.test(part.tagName)) { part.setAttribute("role", "rowgroup"); }
      });
      rows.forEach(function (row) {
        row.setAttribute("role", "row");
        if (row === head) { row.classList.add("stack-head"); }
        Array.prototype.forEach.call(row.cells, function (cell, at) {
          if (row === head) { cell.setAttribute("role", "columnheader"); return; }
          cell.setAttribute("role", cell.tagName === "TH" ? "rowheader" : "cell");
          cell.setAttribute("data-label", names[at] || "");
          if (!cell.children.length && !cell.textContent.trim()) { cell.setAttribute("data-empty", ""); return; }
          var value = document.createElement("div");            // one box for the value, so a cell with several parts sits beside its name
          value.className = "cell-v";
          while (cell.firstChild) { value.appendChild(cell.firstChild); }
          cell.appendChild(value);
        });
      });
    });
  }

  // A table that fits its box scrolls with the page, so its header row can stay in view; a wider one scrolls sideways
  // in its own box. Checked again when the window changes size.
  function markFits() {
    Array.prototype.forEach.call(document.querySelectorAll(".table-scroll"), function (box) {
      var table = box.querySelector("table");
      var fits = Boolean(table) && table.scrollWidth <= box.clientWidth + 1;
      box.toggleAttribute("data-fits", fits);
      hintFor(box, fits);
    });
  }

  // A table that scrolls sideways says so: a line above it (until it is first scrolled) and a faded edge (dialo.js).
  function hintFor(box, fits) {
    var before = box.previousElementSibling;
    var hint = before && before.classList.contains("scroll-hint") ? before : null;
    if (fits) { if (hint) { hint.hidden = true; } return; }
    if (!hint) {
      hint = document.createElement("p");
      hint.className = "scroll-hint";
      hint.setAttribute("aria-hidden", "true");
      hint.textContent = "Swipe sideways to see every column";
      box.parentNode.insertBefore(hint, box);
      box.addEventListener("scroll", function () { box.setAttribute("data-scrolled", ""); hint.hidden = true; }, { passive: true, once: true });
    }
    hint.hidden = box.hasAttribute("data-scrolled");                // back when the table overflows again, unless it was scrolled already
    if (!box.hasAttribute("data-hinted") && window.dialoEdgeHints) {
      box.setAttribute("data-hinted", "");
      window.dialoEdgeHints(box);
    }
  }
  var refit = null;
  window.addEventListener("resize", function () {
    if (refit) { window.cancelAnimationFrame(refit); }
    refit = window.requestAnimationFrame(function () {
      Array.prototype.forEach.call(document.querySelectorAll(".table-scroll[data-fits]"), function (box) {
        box.removeAttribute("data-fits");                        // measure in the scroll box, then decide again
      });
      markFits();
    });
  });

  function setUpDrawer() {
    var side = document.getElementById("side-menu");
    var openBtn = document.querySelector("[data-menu-open]");
    var backdrop = document.querySelector(".side-backdrop");
    if (!side || !openBtn || !backdrop) { return; }
    var narrow = window.matchMedia(NARROW);
    var main = document.querySelector(".main");

    function isOpen() { return document.body.classList.contains("menu-open"); }

    function focusables() {
      return Array.prototype.filter.call(side.querySelectorAll("a[href], button:not([disabled])"), function (el) {
        return el.offsetParent !== null;
      });
    }

    // While open, the drawer is a modal dialog: the page behind it is inert, so neither Tab nor a screen reader
    // can leave it. Both go again when it closes.
    function setModal(on) {
      if (main) { main.inert = on; }
      if (on) {
        side.setAttribute("role", "dialog");
        side.setAttribute("aria-modal", "true");
      } else {
        side.removeAttribute("role");
        side.removeAttribute("aria-modal");
      }
    }

    function open() {
      document.body.classList.add("menu-open");
      backdrop.hidden = false;
      openBtn.setAttribute("aria-expanded", "true");
      setModal(true);
      var current = side.querySelector("nav a[aria-current]") || focusables()[0];
      if (current) { current.focus(); }
    }

    function close(returnFocus) {
      if (!isOpen()) { return; }
      document.body.classList.remove("menu-open");
      backdrop.hidden = true;
      openBtn.setAttribute("aria-expanded", "false");
      setModal(false);
      if (returnFocus) { openBtn.focus(); }
    }

    openBtn.addEventListener("click", function () {
      if (isOpen()) { close(true); } else { open(); }
    });
    Array.prototype.forEach.call(document.querySelectorAll("[data-menu-close]"), function (el) {
      el.addEventListener("click", function () { close(true); });
    });
    side.addEventListener("click", function (event) {
      if (event.target.closest("nav a, [data-palette-open]")) { close(false); }
    });
    document.addEventListener("keydown", function (event) {
      // A dialog over the drawer (the ⌘K palette, the shortcuts) takes its own Esc first
      if (event.key === "Escape" && isOpen() && !document.querySelector("dialog[open]")) {
        event.preventDefault();
        close(true);
      }
    });
    side.addEventListener("keydown", function (event) {
      if (event.key !== "Tab" || !isOpen()) { return; }
      var items = focusables();
      if (!items.length) { return; }
      var first = items[0];
      var last = items[items.length - 1];
      if (event.shiftKey && document.activeElement === first) {
        event.preventDefault();
        last.focus();
      } else if (!event.shiftKey && document.activeElement === last) {
        event.preventDefault();
        first.focus();
      }
    });
    var onWidth = function (event) { if (!event.matches) { close(false); } };
    if (narrow.addEventListener) { narrow.addEventListener("change", onWidth); } else { narrow.addListener(onWidth); }
  }

  // The side menu's "More" group. Folded unless the person opened it (remembered; theme.js sets the class on <html>
  // before the first paint) or one of its pages is open (the server marks the group "here").
  function setUpMore() {
    var group = document.querySelector("[data-nav-more]");
    var toggle = group && group.querySelector("[data-nav-more-toggle]");
    if (!toggle) { return; }
    var root = document.documentElement;
    function isOpen() { return root.classList.contains("more-open") || group.classList.contains("here"); }
    function sync() { toggle.setAttribute("aria-expanded", isOpen() ? "true" : "false"); }
    toggle.addEventListener("click", function () {
      var opening = !isOpen();
      root.classList.toggle("more-open", opening);
      if (!opening) { group.classList.remove("here"); }
      try { localStorage.setItem("dialo-more", opening ? "open" : "closed"); } catch (e) { /* private mode */ }
      sync();
    });
    sync();
  }

  // A link to a folded section (#manage, #webhook...) opens it, so "Rename or delete" in a menu lands on the form.
  // The hash is then dropped, so the same link works again and a page reload doesn't jump back to the section.
  function openTargetedDetails() {
    var id = "";
    try { id = decodeURIComponent((window.location.hash || "").slice(1)); } catch (e) { return; }
    var target = id ? document.getElementById(id) : null;
    if (!target) { return; }
    var details = target.tagName === "DETAILS" ? target : target.closest("details");
    if (!details) { return; }
    Array.prototype.forEach.call(document.querySelectorAll("details.drop[open]"), function (menu) {
      menu.removeAttribute("open");                          // the menu the link was in
    });
    details.open = true;
    details.scrollIntoView({ block: "start" });
    var summary = details.querySelector("summary");
    if (summary) { summary.focus({ preventScroll: true }); }
    if (window.history && history.replaceState) { history.replaceState(null, "", location.pathname + location.search); }
  }

  // A dropdown opens leftward from its button. When that would cut it off (a button near the left edge, or a narrow
  // phone header), it opens rightward, and if it still doesn't fit it slides back inside the screen.
  function fitPanel(panel) {
    panel.classList.remove("panel-left");
    panel.style.transform = "";
    var width = document.documentElement.clientWidth;
    var box = panel.getBoundingClientRect();
    if (box.left < 8) { panel.classList.add("panel-left"); box = panel.getBoundingClientRect(); }
    var shift = box.right > width - 8 ? Math.max(8 - box.left, width - 8 - box.right) : 0;
    if (shift) { panel.style.transform = "translateX(" + Math.round(shift) + "px)"; }
  }

  function keepMenusOnScreen() {
    document.addEventListener("toggle", function (event) {
      var menu = event.target;
      if (!menu.matches || !menu.matches("details.drop") || !menu.open) { return; }
      var panel = menu.querySelector(".panel");
      if (panel) { fitPanel(panel); }
    }, true);                                                  // toggle doesn't bubble: listen while it travels down
  }

  // On a phone a stack of filters (two or more dropdowns or fields beside the search box) is one "Filters" button. The
  // search box stays in sight; everything else waits behind the button, and a mark says when a filter is on (the page
  // shows its "Clear" link then). Wider than a phone the same markup lies flat as before: the folding box is a
  // display:contents wrapper, held open.
  function foldFilters() {
    var narrow = window.matchMedia("(max-width: 600px)");
    var folds = [];
    var FIELD = "select, input:not([type=hidden]):not([type=search]):not([type=submit]):not([type=checkbox]):not([type=radio])";
    Array.prototype.forEach.call(document.querySelectorAll("main form.filters"), function (form) {
      if (form.hasAttribute("data-no-fold") || form.querySelectorAll(FIELD).length < 2) { return; }
      var kids = Array.prototype.slice.call(form.children);
      var search = kids.filter(function (el) { return el.matches("input[type=search]"); })[0] || null;
      var movable = kids.filter(function (el) {
        if (el === search || el.matches("input[type=hidden]")) { return false; }
        if (el.matches("button, a, p, input[type=submit]")) { return !search; }   // with a search box they stay beside it
        return true;
      });
      if (!movable.length) { return; }
      var on = Array.prototype.some.call(form.querySelectorAll("a"), function (a) { return /^clear$/i.test(a.textContent.trim()); });
      var fold = document.createElement("details"), summary = document.createElement("summary"), body = document.createElement("div");
      fold.className = "filters-fold";
      summary.className = "btn ghost";
      summary.textContent = "Filters";
      if (on) {
        var state = document.createElement("span");
        state.className = "filters-on";
        state.textContent = "on";
        summary.appendChild(state);
      }
      body.className = "filters-body";
      fold.appendChild(summary);
      fold.appendChild(body);
      form.insertBefore(fold, movable[0]);
      movable.forEach(function (el) { body.appendChild(el); });
      summary.addEventListener("click", function () { fold.setAttribute("data-touched", ""); });
      folds.push(fold);
    });
    function sync() {
      folds.forEach(function (fold) {
        if (!narrow.matches) { fold.open = true; } else if (!fold.hasAttribute("data-touched")) { fold.open = false; }
      });
    }
    sync();
    if (narrow.addEventListener) { narrow.addEventListener("change", sync); } else { narrow.addListener(sync); }
  }

  // A field named only by its placeholder gets that as its name, so a screen reader says what to type. A field with a
  // label, or its own name, is left alone; pages that update in place are checked again.
  function nameFields(scope) {
    Array.prototype.forEach.call((scope || document).querySelectorAll("main input:not([type=hidden]), main select, main textarea"), function (field) {
      var hint = field.getAttribute("placeholder");
      if (!hint || field.hidden || field.getAttribute("aria-label") || field.getAttribute("aria-labelledby") || field.title) { return; }
      if (field.labels && field.labels.length) { return; }
      field.setAttribute("aria-label", hint.replace(/\s*(…|\.\.\.)$/, "").trim());
    });
  }

  // A link with a line break (or the edge of its box) on both sides is a line to itself, whatever else the box holds.
  function onItsOwnLine(link) {
    function edge(node, step) {
      while (node && node.nodeType === 3 && !node.textContent.trim()) { node = node[step]; }
      return !node || (node.nodeType === 1 && (node.tagName === "BR" || !/^inline/.test(window.getComputedStyle(node).display)));
    }
    return edge(link.previousSibling, "previousSibling") && edge(link.nextSibling, "nextSibling");
  }

  // A link that stands alone (a list entry, a link in a table cell, "See all" beside a heading) gets a 40 px target on a
  // touch screen: data-tap, styled in responsive.css. A link inside a sentence keeps its line, so it is left alone.
  function markTargets() {
    var main = document.querySelector("main");
    Array.prototype.forEach.call(document.querySelectorAll("main a[href]"), function (link) {
      if (link.hasAttribute("data-tap") || link.matches(".btn, .pill, .chip, .iconbtn, .skip-link") || link.closest(".md, .drop, .tabs, th, summary")) { return; }
      var block = link.parentElement;
      if (!block || block === main || block.textContent.length > 400 || window.getComputedStyle(link).display !== "inline") { return; }
      var entry = block.tagName === "LI" && !(link.previousSibling && link.previousSibling.textContent.trim());   // a list entry: the link leads
      var alone = onItsOwnLine(link);
      var rest = block.cloneNode(true);
      Array.prototype.forEach.call(rest.querySelectorAll("a, button, svg, .pill, script, style"), function (el) { el.remove(); });
      if (entry || alone || rest.textContent.replace(/[\s\u00B7\u2022|,;:\u2013\u2014\-\/\u00D7()]+/g, "").length <= 24) { link.setAttribute("data-tap", ""); }
    });
  }

  // The bell, checked every 30 s (also in a background tab, so a rep in a call hears about it): its count is redrawn,
  // and a fresh notetaker alert, mention or reply shows as a browser notification when the person allowed those on
  // Profile. Each notification shows once across tabs (the newest shown id is kept in localStorage). A page left open
  // stops checking after BELL_FOR, or sooner when the server says so (check_for_s: half the session idle time), so a
  // forgotten tab doesn't keep its session in use.
  var BELL_EVERY = 30000, BELL_FOR = 12 * 3600 * 1000, ALERT_KINDS = { notetaker: true, mention: true, reply: true };

  function drawBadge(bell, count) {
    var badge = bell.querySelector(".badge");
    if (!count) { if (badge) { badge.parentNode.removeChild(badge); } }
    else {
      if (!badge) { badge = document.createElement("span"); badge.className = "badge"; bell.appendChild(badge); }
      badge.textContent = count < 100 ? String(count) : "99+";
    }
    bell.setAttribute("aria-label", "Notifications" + (count ? ", " + count + " unread" : ""));
  }

  function safeLink(link) { return typeof link === "string" && /^\/(?!\/)/.test(link) ? link : "/notifications"; }

  function browserAlert(latest) {
    if (!latest || !latest.fresh || !ALERT_KINDS[latest.kind] || !("Notification" in window)) { return; }
    if (Notification.permission !== "granted") { return; }
    var shown = 0;
    try { shown = parseInt(localStorage.getItem("dialo-alerted") || "0", 10) || 0; } catch (e) { return; }
    if (latest.id <= shown) { return; }
    try { localStorage.setItem("dialo-alerted", String(latest.id)); } catch (e) { return; }
    var note = new Notification("Dialo", { body: String(latest.text || ""), tag: "dialo-" + latest.id });
    note.onclick = function () { window.focus(); window.location.href = safeLink(latest.link); note.close(); };
  }

  function watchBell() {
    var bell = document.querySelector("a.bell");
    if (!bell || !window.fetch) { return; }
    var since = Date.now(), timer = null, limit = BELL_FOR;
    function check() {
      if (Date.now() - since > limit) { window.clearInterval(timer); return; }
      fetch("/notifications/unread.json", { credentials: "same-origin", cache: "no-store", headers: { Accept: "application/json" } })
        .then(function (response) { return response.ok ? response.json() : null; })
        .then(function (answer) {
          if (!answer || typeof answer.unread !== "number") { return; }
          if (typeof answer.check_for_s === "number" && answer.check_for_s > 0) { limit = Math.min(BELL_FOR, answer.check_for_s * 1000); }
          drawBadge(bell, answer.unread);
          browserAlert(answer.latest);
        })
        .catch(function () { /* offline for a moment: the next check tries again */ });
    }
    timer = window.setInterval(check, BELL_EVERY);
  }

  // Profile's "Turn on browser alerts": the browser asks once, and the line beside the button says where things stand.
  function setUpAlertsButton() {
    var button = document.querySelector("[data-browser-alerts]");
    var state = document.querySelector("[data-browser-alerts-state]");
    if (!button) { return; }
    function show() {
      if (!("Notification" in window)) { button.hidden = true; if (state) { state.textContent = "This browser can't show alerts."; } return; }
      var now = Notification.permission;
      button.hidden = now !== "default";
      if (state && now === "granted") { state.textContent = "Browser alerts are on for this browser."; }
      if (state && now === "denied") { state.textContent = "This browser blocks Dialo's alerts. Allow them in the site settings to turn them on."; }
    }
    button.addEventListener("click", function () {
      var asked = Notification.requestPermission(show);
      if (asked && asked.then) { asked.then(show); }
    });
    show();
  }

  function start() {
    watchBell();
    setUpAlertsButton();
    wrapTables();
    markTargets();
    foldFilters();
    nameFields();
    document.addEventListener("dialo:live-updated", function () { nameFields(); });
    setUpDrawer();
    setUpMore();
    keepMenusOnScreen();
    openTargetedDetails();
    window.addEventListener("hashchange", openTargetedDetails);
    document.addEventListener("dialo:live-updated", function () { wrapTables(); markTargets(); });
  }

  if (document.readyState === "loading") { document.addEventListener("DOMContentLoaded", start); } else { start(); }
})();
