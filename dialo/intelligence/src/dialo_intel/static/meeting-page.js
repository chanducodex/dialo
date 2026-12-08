/* meeting page (templates/meeting.html only): the AI notes' section index and folds, the suggested questions, and the
   side column that stays in view only when it fits the window. No inline script, no HTML built from text. */
(function () {
  "use strict";

  var FOLDS_KEY = "dialo.notes.folds.v1";

  function remembered() {
    try { return JSON.parse(localStorage.getItem(FOLDS_KEY)) || {}; } catch (e) { return {}; }
  }
  function remember(key, open) {
    var all = remembered();
    all[key] = open;
    try { localStorage.setItem(FOLDS_KEY, JSON.stringify(all)); } catch (e) { /* private browsing: not remembered */ }
  }

  // ---- folds: restore what the reader last left open, remember each change ----------------------------------
  var folds = Array.prototype.slice.call(document.querySelectorAll("details[data-fold]"));
  var saved = remembered();
  folds.forEach(function (fold) {
    var key = fold.getAttribute("data-fold");
    if (typeof saved[key] === "boolean") { fold.open = saved[key]; }
  });
  folds.forEach(function (fold) {
    fold.addEventListener("toggle", function () { remember(fold.getAttribute("data-fold"), fold.open); });
  });

  // a link (or a #hash) to something inside a closed fold opens it first
  function reveal(target) {
    var fold = target && target.closest ? target.closest("details") : null;
    while (fold) {
      if (!fold.open) { fold.open = true; }
      fold = fold.parentElement ? fold.parentElement.closest("details") : null;
    }
  }
  function revealHash() {
    var id = (window.location.hash || "").slice(1);
    if (id) { reveal(document.getElementById(id)); }
  }
  revealHash();
  window.addEventListener("hashchange", revealHash);

  // ---- the player pins to the top; the index sticks just under it --------------------------------------------
  var player = document.querySelector(".player");
  function measurePlayer() {
    var pinned = player && window.getComputedStyle(player).position === "sticky";
    document.documentElement.style.setProperty("--player-h", pinned ? player.offsetHeight + 8 + "px" : "0px");
  }

  // ---- the section index: jump links, with the section being read marked ------------------------------------
  var index = document.querySelector("[data-notes-index]");
  if (index) {
    var links = Array.prototype.slice.call(index.querySelectorAll("a[href^='#sec-']"));
    var byId = {};
    var current = null;
    var mark = function (id) {
      if (id === current || !byId[id]) { return; }
      current = id;
      links.forEach(function (link) {
        if (link === byId[id]) {
          link.setAttribute("aria-current", "true");
          // keep the marked link in view inside the row without moving the page
          var left = link.offsetLeft, right = left + link.offsetWidth;
          if (left < index.scrollLeft) { index.scrollLeft = left - 8; }
          else if (right > index.scrollLeft + index.clientWidth) { index.scrollLeft = right - index.clientWidth + 8; }
        } else { link.removeAttribute("aria-current"); }
      });
    };
    links.forEach(function (link) {
      byId[link.getAttribute("href").slice(1)] = link;
      link.addEventListener("click", function (event) {
        var target = document.getElementById(link.getAttribute("href").slice(1));
        if (!target) { return; }
        event.preventDefault();
        reveal(target);
        target.scrollIntoView({ block: "start" });
        history.replaceState(null, "", "#" + target.id);       // replaceState fires no hashchange: the tab stays put
        mark(target.id);
      });
    });
    // links elsewhere in the notes (the At a glance tiles) behave the same way
    document.querySelectorAll(".glance a[href^='#sec-']").forEach(function (link) {
      link.addEventListener("click", function (event) {
        var target = document.getElementById(link.getAttribute("href").slice(1));
        if (!target) { return; }
        event.preventDefault();
        reveal(target);
        target.scrollIntoView({ block: "start" });
        mark(target.id);
      });
    });
    var sections = folds.filter(function (fold) { return byId[fold.id]; });
    // the section being read: the last one whose top has passed just under the pinned player and index
    var reading = function () {
      var line = index.getBoundingClientRect().bottom + 24;
      var here = sections[0];
      sections.forEach(function (fold) { if (fold.getBoundingClientRect().top <= line) { here = fold; } });
      if (here) { mark(here.id); }
    };
    var queued = false;
    window.addEventListener("scroll", function () {
      if (queued) { return; }
      queued = true;
      window.requestAnimationFrame(function () { queued = false; reading(); });
    }, { passive: true });
    reading();
  }

  // ---- suggested questions fill the Dialo AI box (they don't send it) ----------------------------------------
  document.addEventListener("click", function (event) {
    var chip = event.target.closest ? event.target.closest("[data-ask-fill]") : null;
    if (!chip) { return; }
    var panel = chip.closest("[data-panel]");
    var box = panel ? panel.querySelector("input[name=question]") : null;
    if (!box) { return; }
    box.value = chip.getAttribute("data-ask-fill");
    box.dispatchEvent(new Event("input", { bubbles: true }));
    box.focus();
    box.setSelectionRange(box.value.length, box.value.length);
  });

  // ---- the side column: sticky only when it fits ------------------------------------------------------------
  var aside = document.querySelector("aside.meeting-aside");
  function fitAside() {
    if (!aside) { return; }
    var top = parseFloat(window.getComputedStyle(document.documentElement).getPropertyValue("--top")) || 60;
    var room = window.innerHeight - top - 32;
    var stacked = window.getComputedStyle(aside.parentElement).gridTemplateColumns.split(" ").length < 2;
    aside.classList.toggle("fits", !stacked && aside.offsetHeight <= room);
  }
  function relayout() { measurePlayer(); fitAside(); }
  relayout();
  window.addEventListener("resize", relayout);
  if (player && "ResizeObserver" in window) { new ResizeObserver(measurePlayer).observe(player); }
  if (aside && "ResizeObserver" in window) { new ResizeObserver(fitAside).observe(aside); }
})();
