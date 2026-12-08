// Skills, in two parts.
// 1. Type "/" at the start of an Ask box to pick a saved skill. Picking one fills in its prompt (with
//    {meeting}, {account} and {period} filled in), which can be edited before sending. Without this file, the
//    server expands "/command" itself. Fields opt in with data-skills='[...]' (the list the server rendered).
// 2. The Skills page: New skill, Edit and Customize fill one drawer (<dialog class="sheet">) in place; Delete asks
//    first in a small modal (<dialog class="modal">). Both open as native modal dialogs: the page behind is inert, Esc
//    closes them, focus starts inside and goes back to the button that opened them. Every one of those buttons is
//    also a plain form button that asks the server for the page with the dialog open, so this part only adds comfort.
(function () {
  "use strict";
  var DEFAULTS = { meeting: "my most recent customer meeting", account: "my accounts", period: "the last 7 days" };

  function fill(body, field) {
    return body.replace(/\{(meeting|account|period)\}/g, function (_all, key) {
      return field.getAttribute("data-skill-" + key) || DEFAULTS[key];
    });
  }

  function attach(field) {
    var skills;
    if (field.getAttribute("data-skills-ready")) { return; }    // the script may be included twice
    field.setAttribute("data-skills-ready", "1");
    try { skills = JSON.parse(field.getAttribute("data-skills") || "[]"); } catch (e) { return; }
    if (!skills.length) { return; }
    var list = document.createElement("ul"), active = -1, shown = [];
    list.className = "skill-menu";
    list.setAttribute("role", "listbox");
    list.id = "skills-" + Math.random().toString(36).slice(2);
    list.hidden = true;
    document.body.appendChild(list);              // floats under the field, whatever layout it sits in
    field.setAttribute("aria-controls", list.id);
    field.setAttribute("aria-autocomplete", "list");

    function close() { list.hidden = true; active = -1; field.removeAttribute("aria-activedescendant"); }

    function choose(skill) {
      field.value = fill(skill.body, field);
      close();
      field.focus();
      if (field.setSelectionRange) { field.setSelectionRange(field.value.length, field.value.length); }
    }

    function mark(index) {
      var items = list.querySelectorAll("li");
      Array.prototype.forEach.call(items, function (li, i) { li.setAttribute("aria-selected", i === index ? "true" : "false"); });
      active = index;
      if (items[index]) { field.setAttribute("aria-activedescendant", items[index].id); }
    }

    function render() {
      var match = /^\/([a-z0-9-]*)$/.exec(field.value.trim());
      if (!match) { close(); return; }
      shown = skills.filter(function (s) { return s.command.indexOf(match[1]) === 0 || s.name.toLowerCase().indexOf(match[1]) !== -1; });
      list.textContent = "";
      shown.forEach(function (skill, i) {
        var li = document.createElement("li"), cmd = document.createElement("code"), name = document.createElement("span");
        li.id = list.id + "-" + i;
        li.setAttribute("role", "option");
        cmd.textContent = "/" + skill.command;
        name.textContent = " " + skill.name + (skill.scope === "team" ? " · team" : skill.scope === "personal" ? " · yours" : "");
        li.appendChild(cmd);
        li.appendChild(name);
        li.addEventListener("mousedown", function (event) { event.preventDefault(); choose(skill); });
        list.appendChild(li);
      });
      var box = field.getBoundingClientRect();
      var width = Math.min(Math.max(box.width, 280), window.innerWidth - 16);
      list.style.left = (Math.max(8, Math.min(box.left, window.innerWidth - width - 8)) + window.scrollX) + "px";
      list.style.width = width + "px";
      list.hidden = !shown.length;
      // under the field, or above it when the field sits at the bottom of the window (Chat's composer)
      var tall = list.offsetHeight + 12, above = window.innerHeight - box.bottom < tall && box.top > tall;
      list.style.top = (above ? box.top + window.scrollY - list.offsetHeight - 4 : box.bottom + window.scrollY + 4) + "px";
      mark(shown.length ? 0 : -1);
    }

    field.addEventListener("input", render);
    field.addEventListener("blur", close);
    field.addEventListener("keydown", function (event) {
      if (list.hidden) { return; }
      if (event.key === "ArrowDown") { event.preventDefault(); mark(Math.min(active + 1, shown.length - 1)); }
      else if (event.key === "ArrowUp") { event.preventDefault(); mark(Math.max(active - 1, 0)); }
      else if (event.key === "Enter" || event.key === "Tab") { if (shown[active]) { event.preventDefault(); choose(shown[active]); } }
      else if (event.key === "Escape") { close(); }
    });
  }

  Array.prototype.forEach.call(document.querySelectorAll("[data-skills]"), attach);
})();

(function () {
  "use strict";
  var sheet = document.querySelector("[data-skill-sheet]");
  var asker = document.querySelector("[data-skill-delete-modal]");
  if (!sheet || !asker || typeof sheet.showModal !== "function") { return; }
  var REQUESTS = ["new", "edit", "customize", "delete"];      // what an address asks the page to open (?edit=3)
  var FIELDS = ["name", "command", "body"];
  var form = sheet.querySelector("[data-skill-form]");
  var error = sheet.querySelector("[data-skill-error]");
  var deleteForm = asker.querySelector("[data-skill-delete-form]");
  var cancelDelete = asker.querySelector("[data-skill-delete-cancel]");

  function control(name) { return form.elements.namedItem(name); }

  // The address without what asked for a dialog, so a reload doesn't open it again. A refused save was a POST to
  // /skills or /skills/3/edit; the page itself is /skills.
  function forgetRequest() {
    var params = new URLSearchParams(window.location.search);
    REQUESTS.forEach(function (key) { params.delete(key); });
    var query = params.toString(), next = "/skills" + (query ? "?" + query : "");
    if (next !== window.location.pathname + window.location.search) { history.replaceState(null, "", next); }
  }

  // A dialog of this page, opened as a modal: aria-modal while open, a click on the backdrop closes it unless `keep`
  // says not to, and focus goes back to the button that opened it. Returns the function that opens it.
  function modal(dialog, keep) {
    var opener = null, pressedOutside = false;
    dialog.addEventListener("mousedown", function (event) { pressedOutside = event.target === dialog; });
    dialog.addEventListener("click", function (event) {
      if (event.target === dialog && pressedOutside && !keep()) { dialog.close(); }
    });
    dialog.addEventListener("close", function () {
      dialog.removeAttribute("aria-modal");
      forgetRequest();
      if (opener && document.body.contains(opener)) { opener.focus(); }
      opener = null;
    });
    return function open(from, focus) {
      opener = from;
      if (dialog.open) { dialog.removeAttribute("open"); }       // opened by the server: open it again, as a modal
      dialog.showModal();
      dialog.setAttribute("aria-modal", "true");
      focus.focus();
    };
  }

  // ---- the drawer: New, Edit and Customize fill the one form ----------------------------------------------------
  function draftOf(button) {
    var data = button.dataset;
    return { mode: data.skillOpen, action: data.action || "/skills", title: data.title || "New skill",
             name: data.name || "", command: data.command || "", body: data.body || "", team: data.team === "on" };
  }

  // A fresh form: no message from the server, and no line under a field from the browser's own check (ui.js puts
  // that line in the element named by the field's data-error-id).
  function clearError() {
    error.hidden = true;
    error.textContent = "";
    FIELDS.forEach(function (key) {
      var field = control(key), note = document.getElementById(field.getAttribute("data-error-id") || "");
      var rest = (field.getAttribute("aria-describedby") || "").split(" ").filter(function (id) {
        return id && id !== error.id;
      });
      field.removeAttribute("aria-invalid");
      if (rest.length) { field.setAttribute("aria-describedby", rest.join(" ")); } else { field.removeAttribute("aria-describedby"); }
      if (note) { note.hidden = true; note.textContent = ""; }
    });
  }

  function fill(draft) {
    var share = sheet.querySelector("[data-skill-share]"), team = control("team");
    form.setAttribute("action", draft.action);
    sheet.querySelector("[data-skill-title]").textContent = draft.title;
    FIELDS.forEach(function (key) { control(key).value = draft[key]; });
    if (share) { share.hidden = draft.mode === "edit"; }        // an edit keeps the skill where it is
    if (team) { team.checked = draft.team; }
    clearError();
  }

  function snapshot() {
    var team = control("team");
    return FIELDS.map(function (key) { return control(key).value; }).concat(team && team.checked ? "team" : "").join("\n");
  }

  var untouched = "";
  var openSheet = modal(sheet, function () { return snapshot() !== untouched; });   // a stray click keeps typed text
  function showSheet(from) {
    openSheet(from, form.querySelector('[aria-invalid="true"]') || control("name"));
    untouched = error.hidden ? snapshot() : "";                // a form sent back to be fixed counts as typed
  }

  // ---- Delete asks first ------------------------------------------------------------------------------------------
  var openAsker = modal(asker, function () { return false; });
  function ask(button) {
    var data = button.dataset;
    deleteForm.setAttribute("action", data.action);
    asker.querySelector("[data-skill-delete-command]").textContent = "/" + data.command;
    asker.querySelector("[data-skill-delete-name]").textContent = data.name;
    asker.querySelector("[data-skill-delete-team]").hidden = data.scope !== "team";
    openAsker(button, cancelDelete);
  }

  document.addEventListener("click", function (event) {
    var button = event.target.closest ? event.target.closest("[data-skill-open], [data-skill-delete]") : null;
    if (!button) { return; }
    event.preventDefault();                                     // open it here instead of asking the server
    if (button.hasAttribute("data-skill-delete")) { ask(button); return; }
    fill(draftOf(button));
    showSheet(button);
  });

  // Writing help (ai-assist.js) floats its menu on <body>, which an open modal dialog makes inert and covers: while
  // the drawer is open, a menu that appears there moves into the drawer, and its first action takes the focus.
  if (window.MutationObserver) {
    new MutationObserver(function (changes) {
      if (!sheet.open) { return; }
      changes.forEach(function (change) {
        Array.prototype.forEach.call(change.addedNodes, function (node) {
          if (node.nodeType !== 1 || !node.classList.contains("ai-pop")) { return; }
          sheet.appendChild(node);
          var first = node.querySelector('[role="menuitem"]');
          if (first) { first.focus({ preventScroll: true }); }
        });
      });
    }).observe(document.body, { childList: true });
  }

  // ---- opened by the server (a link without script, or a refused save sent back): the same dialogs, as modals ----
  function requestedBy() {
    var params = new URLSearchParams(window.location.search);
    var posted = /^\/skills\/(\d+)\/edit$/.exec(window.location.pathname);
    var buttons = Array.prototype.slice.call(document.querySelectorAll('button[form="skill-open"]'));
    var asked = buttons.filter(function (b) {
      return params.get(b.name) === b.value || (posted !== null && b.name === "edit" && b.value === posted[1]);
    });
    return asked[0] || buttons[0];                              // else the page's own New skill button
  }
  if (sheet.open) {
    asker.removeAttribute("open");                              // one dialog at a time, the drawer first
    showSheet(requestedBy());
  } else if (asker.open) {
    openAsker(requestedBy(), cancelDelete);
  }
})();
