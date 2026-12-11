// Writing help: a sparkles button on every textarea marked data-ai-assist="<kind>" (data-ai-actions="a b" narrows the
// actions). Select text (or use the whole box), pick an action (Ctrl J / ⌘J opens the menu), and Dialo writes a
// suggestion below the box. Nothing changes until you choose Replace or Insert below; both go through the browser's own
// editing, so Ctrl Z undoes them, and "Undo" stays offered for a few seconds. The suggestion is plain text, shown with
// textContent only (CSP: no inline scripts). Without this file the boxes work exactly as before.
(function () {
  "use strict";
  var kit = document.getElementById("ai-assist-kit");
  if (!kit || !window.fetch || !window.Promise || !document.querySelector) { return; }

  var isMac = /Mac|iPhone|iPad/.test(navigator.platform || navigator.userAgent || "");
  var SHORTCUT = isMac ? "⌘J" : "Ctrl J", UNDO = isMac ? "⌘Z" : "Ctrl Z";
  var MAX_TEXT = 8000, UNDO_MS = 8000, GIVE_UP_MS = 75000, WAIT_OWN_MS = 70000;
  var ACTIONS = {
    improve: ["Improve writing", "edit"], grammar: ["Fix spelling and grammar", "edit"],
    shorter: ["Make shorter", "edit"], longer: ["Make longer", "edit"],
    professional: ["More professional", "tone"], friendly: ["Friendlier", "tone"],
    bullets: ["Format as bullet points", "format"], summarise: ["Summarise", "format"],
    email: ["Turn into a follow-up email", "format"]
  };
  var GROUPS = [["edit", "Edit"], ["tone", "Tone"], ["format", "Reformat"]];
  var GENERAL = ["improve", "grammar", "shorter", "longer", "professional", "friendly", "bullets", "summarise"];
  var DEFAULTS = {                     // the same lists the server allows for each kind of box (writing.py)
    notes: GENERAL.concat(["email"]), chat: ["improve", "grammar"],
    "email-template": ["improve", "grammar", "shorter", "professional", "friendly"],
    "ai-field": ["improve", "grammar", "shorter", "longer", "professional"],
    summary: ["improve", "grammar", "shorter"],
    "follow-up": ["improve", "grammar", "shorter", "professional", "friendly"]
  };
  var counter = 0, openMenu = null;

  Array.prototype.forEach.call(document.querySelectorAll("[data-kbd-mod-j]"), function (k) { k.textContent = SHORTCUT; });

  function el(tag, className, text) {
    var node = document.createElement(tag);
    if (className) { node.className = className; }
    if (text) { node.textContent = text; }
    return node;
  }
  function sparkles() {
    var svg = kit.content ? kit.content.querySelector("svg") : kit.querySelector("svg");
    return svg ? svg.cloneNode(true) : el("span", "", "✨");
  }
  function button(label, className, onClick) {
    var b = el("button", className, label);
    b.type = "button";
    b.addEventListener("click", onClick);
    return b;
  }
  function number(n) { return n.toLocaleString ? n.toLocaleString() : String(n); }

  // ---- the menu: one at a time, floating over the page so no card or side panel clips it ---------------------------
  function closeMenu(refocus) {
    if (!openMenu) { return; }
    var was = openMenu;
    openMenu = null;
    window.removeEventListener("scroll", was.reposition, true);
    window.removeEventListener("resize", was.reposition);
    document.removeEventListener("mousedown", was.outside, true);
    if (was.pop.parentNode) { was.pop.parentNode.removeChild(was.pop); }
    was.assist.trigger.setAttribute("aria-expanded", "false");
    if (refocus) { (was.fromKeys ? was.assist.field : was.assist.trigger).focus({ preventScroll: true }); }
  }

  function showMenu(assist, fromKeys) {
    closeMenu(false);
    var scope = assist.scope(), problem = assist.problem(scope);
    var pop = el("div", "ai-pop"), id = "ai-menu-" + (++counter);
    var head = el("p", "ai-pop-head", problem || (scope.selected ? "Rewrite your selection" : "Rewrite the whole text"));
    if (problem) { head.className += " warn"; }
    head.id = id + "-head";
    var menu = el("div", "ai-menu");
    menu.id = id;
    menu.setAttribute("role", "menu");
    menu.setAttribute("aria-labelledby", id + "-head");
    var items = [];
    GROUPS.forEach(function (group) {
      var keys = assist.actions.filter(function (key) { return ACTIONS[key][1] === group[0]; });
      if (!keys.length) { return; }
      var box = el("div", "ai-menu-group");
      box.setAttribute("role", "group");
      box.setAttribute("aria-label", group[1]);
      if (assist.actions.length > 3) { box.appendChild(el("div", "ai-menu-label", group[1])).setAttribute("aria-hidden", "true"); }
      keys.forEach(function (key) {
        var item = button(ACTIONS[key][0], "ai-menu-item", function () {
          if (problem) { return; }
          closeMenu(false);
          assist.run(key, 1, scope);
        });
        item.setAttribute("role", "menuitem");
        item.tabIndex = -1;
        if (problem) { item.setAttribute("aria-disabled", "true"); }
        box.appendChild(item);
        items.push(item);
      });
      menu.appendChild(box);
    });
    var foot = el("p", "ai-pop-foot");
    foot.appendChild(document.createTextNode("Nothing changes until you choose. "));
    foot.appendChild(el("kbd", "", SHORTCUT));
    pop.appendChild(head);
    pop.appendChild(menu);
    pop.appendChild(foot);
    document.body.appendChild(pop);

    function reposition() {
      var r = assist.trigger.getBoundingClientRect(), w = pop.offsetWidth, h = pop.offsetHeight;
      if (!r.width && !r.height) { r = assist.field.getBoundingClientRect(); }
      var below = window.innerHeight - r.bottom, left = Math.min(Math.max(8, r.right - w), window.innerWidth - w - 8);
      var top = below >= h + 12 || below >= r.top ? r.bottom + 6 : r.top - h - 6;
      pop.style.left = Math.round(left) + "px";
      pop.style.top = Math.round(Math.max(8, top)) + "px";
    }
    function move(to) {
      var i = (to + items.length) % items.length;
      items[i].focus();
    }
    menu.addEventListener("keydown", function (event) {
      var at = items.indexOf(document.activeElement);
      // the menu's keys are its own: "g", "/" or "?" here must not reach the page's shortcuts (palette.js)
      if (!event.ctrlKey && !event.metaKey && !event.altKey) { event.stopPropagation(); }
      if (event.key === "ArrowDown") { event.preventDefault(); move(at + 1); }
      else if (event.key === "ArrowUp") { event.preventDefault(); move(at - 1); }
      else if (event.key === "Home") { event.preventDefault(); move(0); }
      else if (event.key === "End") { event.preventDefault(); move(items.length - 1); }
      else if (event.key === "Escape") { event.preventDefault(); event.stopPropagation(); closeMenu(true); }
      else if (event.key === "Tab") { event.preventDefault(); closeMenu(true); }
      else if ((isMac ? event.metaKey : event.ctrlKey) && (event.key || "").toLowerCase() === "j") {
        event.preventDefault();
        closeMenu(true);
      }
      else if (event.key.length === 1 && /\S/.test(event.key)) {     // type a letter to jump to the action
        var letter = event.key.toLowerCase();
        for (var n = 1; n <= items.length; n++) {
          var item = items[(at + n) % items.length];
          if (item.textContent.charAt(0).toLowerCase() === letter) { item.focus(); break; }
        }
      }
    });
    openMenu = {
      assist: assist, pop: pop, fromKeys: fromKeys, reposition: reposition,
      outside: function (event) {
        if (!pop.contains(event.target) && !assist.trigger.contains(event.target)) { closeMenu(false); }
      }
    };
    pop.addEventListener("focusout", function (event) {     // focus moved on to something else on the page
      var to = event.relatedTarget;
      if (to && !pop.contains(to) && to !== assist.trigger) { closeMenu(false); }
    });
    window.addEventListener("scroll", reposition, true);
    window.addEventListener("resize", reposition);
    document.addEventListener("mousedown", openMenu.outside, true);
    assist.trigger.setAttribute("aria-expanded", "true");
    assist.trigger.setAttribute("aria-controls", id);
    reposition();
    if (items.length) { items[0].focus({ preventScroll: true }); }
  }

  // ---- one box with writing help ----------------------------------------------------------------------------------
  function attach(field) {
    if (field.getAttribute("data-ai-ready")) { return; }
    var kind = field.getAttribute("data-ai-assist") || "notes";
    var allowed = DEFAULTS[kind] || GENERAL;
    var wanted = (field.getAttribute("data-ai-actions") || "").split(/\s+/).filter(Boolean);
    var actions = (wanted.length ? wanted : allowed).filter(function (key) {
      return ACTIONS[key] && allowed.indexOf(key) !== -1;
    });
    if (!actions.length) { return; }
    field.setAttribute("data-ai-ready", "1");

    var host = field.parentElement, style = host ? window.getComputedStyle(host) : null;
    var inline = !!style && /flex/.test(style.display) && !/column/.test(style.flexDirection);
    var anchor = inline ? field : (field.closest("label") || field);     // never put a button inside a <label>
    var trigger = button("", inline ? "composer-btn ai-trigger" : "btn ghost small ai-trigger", function () {
      if (openMenu && openMenu.assist === assist) { closeMenu(true); } else { showMenu(assist, false); }
    });
    trigger.appendChild(sparkles());
    if (!inline) { trigger.appendChild(el("span", "ai-trigger-label", "AI")); }
    trigger.setAttribute("aria-label", "AI writing help");      // includes the visible "AI"
    trigger.title = "Writing help: rewrite, shorten, fix grammar (" + SHORTCUT + ")";
    trigger.setAttribute("aria-haspopup", "menu");
    trigger.setAttribute("aria-expanded", "false");
    trigger.setAttribute("aria-keyshortcuts", "Control+J Meta+J");
    var dock = inline ? trigger : el("div", "ai-dock");
    if (!inline) { dock.appendChild(trigger); field.classList.add("ai-field"); }
    anchor.insertAdjacentElement("afterend", dock);
    if (!inline) {                       // a zero-height dock in a grid or flex column must not add a gap of its own
      var outer = window.getComputedStyle(dock.parentElement), gap = parseFloat(outer.rowGap || "0") || 0;
      if (gap && /grid|flex/.test(outer.display)) { dock.style.marginTop = -gap + "px"; }
    }
    var panelAfter = inline ? host : dock;
    var panel = null, job = null, request = null, undoTimer = 0;

    function place() {
      if (inline) { return; }
      var f = field.getBoundingClientRect(), d = dock.getBoundingClientRect();
      if (!f.width || !f.height) { return; }
      var cs = window.getComputedStyle(field), grip = cs.resize === "none" ? 0 : 12;
      var bar = Math.max(0, field.offsetWidth - field.clientWidth - parseFloat(cs.borderLeftWidth || 0) - parseFloat(cs.borderRightWidth || 0));
      trigger.style.right = Math.round(d.right - f.right + 6 + Math.max(bar, grip)) + "px";
      trigger.style.bottom = Math.round(d.top - f.bottom + 6) + "px";
    }
    if (window.ResizeObserver) { new ResizeObserver(place).observe(field); }
    window.addEventListener("resize", place);
    place();

    function scope() {
      var value = field.value, start = field.selectionStart || 0, end = field.selectionEnd || 0;
      var selected = end > start && value.slice(start, end).trim() !== "";
      if (!selected) { start = 0; end = value.length; }
      while (start < end && /\s/.test(value.charAt(start))) { start++; }
      while (end > start && /\s/.test(value.charAt(end - 1))) { end--; }
      return { start: start, end: end, text: value.slice(start, end), selected: selected };
    }
    function problem(at) {
      if (field.disabled || field.readOnly) { return "This box can't be changed right now."; }
      if (!at.text) { return "Write something first, then Dialo can rewrite it."; }
      if (at.text.length > MAX_TEXT) {
        return "Dialo can rewrite up to " + number(MAX_TEXT) + " characters at a time (this is " + number(at.text.length) +
               "). Select part of it.";
      }
      return "";
    }
    function limit() { var n = parseInt(field.getAttribute("maxlength") || "", 10); return n > 0 ? n : 0; }

    // ---- the suggestion panel: a lasting live region (what screen readers hear) and the part that is redrawn ----
    var live = null, body = null, retryTimer = 0;
    function ensurePanel() {
      if (panel) { return panel; }
      panel = el("section", "ai-panel");
      panel.setAttribute("aria-label", "Dialo's writing suggestion");
      panel.tabIndex = -1;
      live = el("p", "ai-status sr");
      live.setAttribute("role", "status");
      body = el("div", "ai-panel-body");
      panel.appendChild(live);
      panel.appendChild(body);
      panel.addEventListener("keydown", function (event) {
        if (event.key === "Escape") { event.preventDefault(); event.stopPropagation(); cancel(); }
      });
      panelAfter.insertAdjacentElement("afterend", panel);
      return panel;
    }
    function say(text) {                 // emptied first, so the same words are announced again
      ensurePanel();
      live.textContent = "";
      window.setTimeout(function () { live.textContent = text; }, 60);
    }
    function render(parts, focusOn, announce) {
      var p = ensurePanel(), hadFocus = p.contains(document.activeElement);
      window.clearTimeout(undoTimer);
      while (body.firstChild) { body.removeChild(body.firstChild); }
      parts.forEach(function (part) { if (part) { body.appendChild(part); } });
      p.hidden = false;
      if (announce) { say(announce); }
      // focus follows the panel only when the person is working in it (never pulled out of the box they type in)
      if (focusOn && (hadFocus || !document.activeElement || document.activeElement === document.body)) {
        focusOn.focus({ preventScroll: true });
      } else if (hadFocus && !p.contains(document.activeElement)) {
        field.focus({ preventScroll: true });
      }
      p.scrollIntoView({ block: "nearest", behavior: "smooth" });
    }
    function head(label) {
      var h = el("div", "ai-panel-head");
      var badge = el("span", "ai-badge");
      badge.appendChild(sparkles());
      badge.appendChild(el("span", "", label));
      h.appendChild(badge);
      if (job) { h.appendChild(el("span", "muted small", job.scope.selected ? "your selection" : "the whole text")); }
      return h;
    }
    function row(buttons) {
      var r = el("div", "ai-panel-actions");
      buttons.forEach(function (b) { if (b) { r.appendChild(b); } });
      return r;
    }
    function status(text, kind) {        // errors are alerts; everything else is announced through `live`
      var s = el("p", "ai-status" + (kind ? " " + kind : ""), text);
      if (kind === "err") { s.setAttribute("role", "alert"); }
      return s;
    }
    function hide() {
      window.clearTimeout(undoTimer);
      if (!panel) { return; }
      if (panel.contains(document.activeElement)) { field.focus({ preventScroll: true }); }
      panel.hidden = true;
      live.textContent = "";
      while (body.firstChild) { body.removeChild(body.firstChild); }
    }
    function hideSoon(ms) {              // not while the person is on it (a keyboard user tabbing to Undo)
      window.clearTimeout(undoTimer);
      undoTimer = window.setTimeout(function () {
        if (panel && (panel.contains(document.activeElement) || panel.matches(":hover"))) { hideSoon(2000); return; }
        hide();
      }, ms);
    }
    function stop() {
      window.clearTimeout(retryTimer);
      if (request) { request.abort(); request = null; }
    }
    function cancel() {
      stop();
      var at = job && job.scope;
      job = null;
      hide();
      field.focus({ preventScroll: true });
      if (at && field.value.slice(at.start, at.end) === at.text) { field.setSelectionRange(at.start, at.end); }
    }
    if (field.form) {                    // sending the form (a chat question) ends any suggestion for it
      field.form.addEventListener("submit", function () { if (panel && !panel.hidden) { stop(); job = null; hide(); } });
    }

    function skeleton() {                // the Dialo loader (static/loader.js) while the suggestion is written
      var s = el("div", "ai-loading");
      if (window.DialoLoader) { s.appendChild(window.DialoLoader.node("md")); }   // no label: the status line says it
      return s;
    }
    function run(action, attempt, at) {
      stop();
      var issue = problem(at);
      job = { action: action, attempt: attempt, scope: at, since: Date.now() };
      if (issue) { showError(issue); return; }
      render([head(ACTIONS[action][0]), status("Dialo is writing…", "busy"), skeleton(),
              row([button("Cancel", "btn ghost small", cancel)])], ensurePanel(), "Dialo is writing…");
      send(job);
    }
    function send(mine) {
      var at = mine.scope, room = limit() ? limit() - (field.value.length - (at.end - at.start)) : null;
      var controller = window.AbortController ? new AbortController() : null;
      var giveUp = window.setTimeout(function () { if (controller) { controller.abort(); } }, GIVE_UP_MS);
      request = controller;
      fetch("/ai/write", {
        method: "POST", credentials: "same-origin", signal: controller ? controller.signal : undefined,
        headers: { "Content-Type": "application/json", "Accept": "application/json" },
        body: JSON.stringify({ action: mine.action, text: at.text, field_kind: kind, max_chars: room, attempt: mine.attempt })
      }).then(function (response) {
        var type = response.headers.get("content-type") || "";
        if (type.indexOf("application/json") === -1) {
          throw new Error(response.redirected ? "Your session ended. Reload the page and sign in again."
                                              : "Dialo can't be reached right now. Try again in a moment.");
        }
        return response.json().then(function (answer) {
          // Your own earlier suggestion (one you cancelled) is still being written: wait for it, then go
          if (response.status === 429 && answer.reason === "own" && Date.now() - mine.since < WAIT_OWN_MS) { return { wait: true }; }
          if (!response.ok || typeof answer.text !== "string") { throw new Error(answer.error || "Dialo couldn't write that just now."); }
          return answer;
        });
      }).then(function (answer) {
        if (job !== mine) { return; }
        request = null;
        if (answer.wait) {
          var note = body.querySelector(".ai-status.busy");
          if (note) { note.textContent = "Finishing your last suggestion first…"; }
          retryTimer = window.setTimeout(function () { if (job === mine) { send(mine); } }, 2500);
          return;
        }
        showResult(answer.text, answer.check || []);
      }).catch(function (error) {
        if (job !== mine) { return; }
        request = null;
        if (error && error.name === "AbortError") {
          showError("Dialo took too long to write that. Try again, or pick a shorter piece of text.");
          return;
        }
        showError(error && error.message && error.name !== "TypeError" ? error.message
                  : "Dialo can't be reached right now. Check your connection and try again.");
      }).then(function () { window.clearTimeout(giveUp); });
    }
    function again() { if (job) { run(job.action, Math.min(job.attempt + 1, 9), job.scope); } }

    function showError(message) {
      render([head(job ? ACTIONS[job.action][0] : "Writing help"), status(message, "err"),
              row([job && !problem(job.scope) ? button("Try again", "btn ghost small", again) : null,
                   button("Close", "btn ghost small", cancel)])], panel);
    }

    function showResult(text, check) {
      var at = job.scope, max = limit(), result = el("div", "ai-result", text);
      result.tabIndex = 0;                // a long suggestion scrolls: keyboard users can reach and scroll it
      result.setAttribute("role", "textbox");
      result.setAttribute("aria-readonly", "true");
      result.setAttribute("aria-multiline", "true");
      result.setAttribute("aria-label", "Suggested text");
      var replaceLen = field.value.length - (at.end - at.start) + text.length;
      var insertLen = field.value.length + text.length + 3;       // up to two line breaks before it and one after
      var tooBig = max && replaceLen > max, insertTooBig = max && insertLen > max;
      var note = check.length ? status("Check before using: " + check.join(", ") + ". Your text didn't have " +
                                       (check.length === 1 ? "it." : "these."), "warn") : null;
      var room = tooBig ? status("Too long for this box by " + number(replaceLen - max) + " characters. Try again, or " +
                                 "pick Make shorter.", "warn") : null;
      var replace = button("Replace", "btn small ai-replace", function () { apply("replace", text); });
      var insert = button("Insert below", "btn ghost small ai-insert", function () { apply("insert", text); });
      replace.disabled = !!tooBig;
      insert.disabled = !!insertTooBig;
      render([head(ACTIONS[job.action][0]), result, note, room,
              row([replace, insert, button("Try again", "btn ghost small", again), button("Cancel", "btn ghost small", cancel)])],
             tooBig ? (insertTooBig ? null : insert) : replace,
             "Suggestion ready. Nothing has changed yet: Replace, Insert below, Try again or Cancel.");
    }

    // ---- changing the box: the browser's own editing, so Ctrl Z undoes it ----
    function edit(start, end, text) {
      if (!text && start === end) { return; }
      field.focus({ preventScroll: true });
      field.setSelectionRange(start, end);
      var done = false;
      try { done = document.execCommand(text ? "insertText" : "delete", false, text); } catch (e) { done = false; }
      if (!done && !field.readOnly && !field.disabled) {   // no execCommand: still change it, and tell other scripts
        field.setRangeText(text, start, end, "end");
        field.dispatchEvent(new Event("input", { bubbles: true }));
      }
    }
    function where(at) {
      var value = field.value;
      if (value.slice(at.start, at.end) === at.text) { return at.start; }
      var found = value.indexOf(at.text);
      return found !== -1 && found === value.lastIndexOf(at.text) ? found : -1;
    }
    function apply(how, text) {
      if (!job) { return; }
      if (field.disabled || field.readOnly) { showResultNote("This box can't be changed right now. Try again in a moment."); return; }
      var at = job.scope, start, end, inserted, before;
      if (how === "replace") {
        start = where(at);
        if (start === -1) {
          showResultNote("Your text changed while Dialo was writing, so it can't be replaced safely. Insert below still works.");
          return;
        }
        end = start + at.text.length;
        inserted = text;
        before = at.text;
      } else {
        var value = field.value, anchorAt = where(at), stop = anchorAt === -1 ? value.length : anchorAt + at.text.length;
        var lineEnd = value.indexOf("\n", stop);
        start = end = lineEnd === -1 ? value.length : lineEnd;
        var lead = value.slice(0, start), rest = value.slice(start);
        var sep = !lead.trim() ? "" : /\n\n$/.test(lead) ? "" : /\n$/.test(lead) ? "\n" : "\n\n";
        inserted = sep + text + (rest && !/^\n\n/.test(rest) ? "\n" : "");
        before = "";
      }
      var max = limit(), lengthBefore = field.value.length;
      if (max && lengthBefore - (end - start) + inserted.length > max) {    // the box filled up since the suggestion came
        showResultNote("It no longer fits in this box: shorten your text, or Try again.");
        return;
      }
      edit(start, end, inserted);
      var putIn = Math.max(0, field.value.length - (lengthBefore - (end - start)));
      if (field.value.slice(start, start + putIn) !== inserted) { inserted = field.value.slice(start, start + putIn); }
      var after = field.value;           // what the box holds right after the change: Undo only while it still does
      field.classList.remove("ai-flash");
      void field.offsetWidth;
      field.classList.add("ai-flash");
      var label = how === "replace" ? "Replaced." : "Added below.";
      var undo = button("Undo", "linkbtn small", function () {
        if (field.value !== after) {
          render([status("The text has changed since, so use " + UNDO + " in the box to step back.", "warn")], null,
                 "The text has changed since. Use " + UNDO + " in the box.");
          hideSoon(4000);
          return;
        }
        edit(start, start + inserted.length, before);
        field.setSelectionRange(start, start + before.length);
        render([status("Undone.", "ok")], null, "Undone.");
        hideSoon(2500);
      });
      var done = status(label + " ", "ok");
      done.appendChild(undo);
      done.appendChild(el("span", "muted", " or " + UNDO + " in the box"));
      render([done], null, label + " Undo is offered for a few seconds, or press " + UNDO + ".");
      job = null;
      hideSoon(UNDO_MS);
    }
    function showResultNote(message) {
      var replace = body && body.querySelector(".ai-replace");
      if (replace && /changed|no longer fits|can't be changed/.test(message)) { replace.disabled = true; }
      var note = status(message, "err");
      var actions = body && body.querySelector(".ai-panel-actions");
      if (actions) { body.insertBefore(note, actions); }
      var insert = body && body.querySelector(".ai-insert");
      if (insert && !insert.disabled) { insert.focus(); }
    }

    field.addEventListener("keydown", function (event) {
      var mod = isMac ? event.metaKey : event.ctrlKey;
      if (mod && !event.altKey && !event.shiftKey && (event.key || "").toLowerCase() === "j") {
        event.preventDefault();
        showMenu(assist, true);
      }
    });

    var assist = { field: field, trigger: trigger, actions: actions, scope: scope, problem: problem, run: run };
    return assist;
  }

  Array.prototype.forEach.call(document.querySelectorAll("textarea[data-ai-assist]"), attach);
  // Boxes added later (a reply form, a page part reloaded by script) get writing help too
  if (window.MutationObserver) {
    new MutationObserver(function (changes) {
      changes.forEach(function (change) {
        Array.prototype.forEach.call(change.addedNodes, function (node) {
          if (node.nodeType !== 1) { return; }
          if (node.matches("textarea[data-ai-assist]")) { attach(node); }
          else if (node.querySelector("textarea[data-ai-assist]")) {
            Array.prototype.forEach.call(node.querySelectorAll("textarea[data-ai-assist]"), attach);
          }
        });
      });
    }).observe(document.body, { childList: true, subtree: true });
  }
})();
