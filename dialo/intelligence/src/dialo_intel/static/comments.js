// Comments on a meeting: pin a comment to the player's current moment, @mention colleagues. (Deleting asks first in the page-wide dialog, confirm.js.)
// No inline scripts (CSP script-src 'self'); every name goes into the page with textContent only.
(function () {
  "use strict";
  var $ = function (selector, scope) { return Array.prototype.slice.call((scope || document).querySelectorAll(selector)); };
  var player = document.getElementById("player");

  function clock(seconds) {
    var s = Math.max(0, Math.floor(seconds || 0)), h = Math.floor(s / 3600), m = Math.floor((s % 3600) / 60), r = s % 60;
    var mm = h ? String(m).padStart(2, "0") : String(m);
    return (h ? h + ":" : "") + mm + ":" + String(r).padStart(2, "0");
  }

  // Pin a new comment to where the recording is now.
  $("form[data-pin-form]").forEach(function (form) {
    var toggle = form.querySelector("[data-pin-toggle]"), value = form.querySelector("[data-pin-value]");
    var label = form.querySelector("[data-pin-label]");
    function refresh() {
      if (label) { label.textContent = player && toggle && toggle.checked ? "(at " + clock(player.currentTime) + ")" : ""; }
    }
    if (player) { player.addEventListener("timeupdate", refresh); player.addEventListener("seeked", refresh); }
    if (toggle) { toggle.addEventListener("change", refresh); }
    refresh();
    form.addEventListener("submit", function () {
      if (value) { value.value = player && toggle && toggle.checked ? player.currentTime.toFixed(1) : ""; }
    });
  });

  // @mentions: type @ and pick a colleague; the name goes into the text as "@Name".
  var people = null, loading = null;
  function loadPeople() {
    if (people) { return Promise.resolve(people); }
    if (!loading) {
      loading = fetch("/colleagues.json", { credentials: "same-origin", headers: { "Accept": "application/json" } })
        .then(function (r) { return r.ok ? r.json() : []; })
        .then(function (list) { people = Array.isArray(list) ? list : []; return people; })
        .catch(function () { people = []; return people; });
    }
    return loading;
  }

  function attach(area) {
    var menu = document.createElement("div"), options = [], active = -1, start = -1;
    menu.className = "mention-menu";
    menu.setAttribute("role", "listbox");
    menu.hidden = true;
    area.parentNode.style.position = "relative";
    area.parentNode.appendChild(menu);
    area.setAttribute("aria-autocomplete", "list");

    function close() { menu.hidden = true; options = []; active = -1; start = -1; area.removeAttribute("aria-activedescendant"); }
    function mark(i) {
      active = i;
      $("[role=option]", menu).forEach(function (el, n) { el.setAttribute("aria-selected", n === i ? "true" : "false"); });
      if (options[i]) { area.setAttribute("aria-activedescendant", "mention-" + options[i].id); }
    }
    function choose(person) {
      var before = area.value.slice(0, start), after = area.value.slice(area.selectionStart);
      var text = "@" + person.name + " ";
      area.value = before + text + after;
      var caret = before.length + text.length;
      area.setSelectionRange(caret, caret);
      close();
      area.focus();
    }
    function show(query) {
      var q = query.toLowerCase();
      options = people.filter(function (p) { return p.name && p.name.toLowerCase().indexOf(q) !== -1; }).slice(0, 8);
      menu.textContent = "";
      if (!options.length) { close(); return; }
      options.forEach(function (person, i) {
        var item = document.createElement("div");
        item.setAttribute("role", "option");
        item.id = "mention-" + person.id;
        item.textContent = person.name;
        item.addEventListener("mousedown", function (event) { event.preventDefault(); choose(person); });
        menu.appendChild(item);
      });
      menu.style.top = (area.offsetTop + area.offsetHeight + 2) + "px";
      menu.style.left = area.offsetLeft + "px";
      menu.hidden = false;
      mark(0);
    }
    area.addEventListener("input", function (event) {
      if (event.data && event.data.length > 1) { close(); return; }   // text put in whole (writing help) isn't typing
      var upto = area.value.slice(0, area.selectionStart), match = /(^|\s)@([^\s@]{0,30}(?: [^\s@]{0,30})?)$/.exec(upto);
      if (!match) { close(); return; }
      start = upto.length - match[2].length - 1;
      loadPeople().then(function () { show(match[2]); });
    });
    area.addEventListener("keydown", function (event) {
      if (menu.hidden) { return; }
      if (event.key === "ArrowDown") { event.preventDefault(); mark((active + 1) % options.length); }
      else if (event.key === "ArrowUp") { event.preventDefault(); mark((active - 1 + options.length) % options.length); }
      else if (event.key === "Enter" || event.key === "Tab") { if (options[active]) { event.preventDefault(); choose(options[active]); } }
      else if (event.key === "Escape") { event.preventDefault(); close(); }
    });
    area.addEventListener("blur", function () { setTimeout(close, 150); });
  }
  $("textarea[data-mentions]").forEach(attach);
})();
