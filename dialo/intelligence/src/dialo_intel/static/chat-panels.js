// Dialo AI, Chat: your chats on the left and the Context panel on the right. While a panel sits beside the
// conversation, its header button hides or shows it, and this computer remembers (theme.js applies that before the
// first paint). With less room a panel slides over the conversation instead: Esc, the backdrop, its close button or
// a link inside closes it, and focus goes back to the button that opened it. Also: the chat list filters as you type,
// a ⋯ menu in the list opens in full however the list is scrolled, and deleting a chat asks first.
(function () {
  "use strict";
  var app = document.querySelector("[data-chat-app]");
  if (!app) { return; }
  var root = document.documentElement;
  var backdrop = app.querySelector("[data-panel-backdrop]");
  var PANELS = {
    rail: { el: document.getElementById("chat-rail"), off: "chat-rail-off", open: "rail-open", key: "dialo-chat-rail" },
    context: { el: document.getElementById("chat-context"), off: "chat-context-off", open: "context-open", key: "dialo-chat-context" }
  };
  var toggles = Array.prototype.slice.call(app.querySelectorAll("[data-panel-toggle]"));
  var opener = null;

  function sliding(panel) { return panel.el && window.getComputedStyle(panel.el).position === "absolute"; }
  function shown(name) {
    var panel = PANELS[name];
    return sliding(panel) ? app.classList.contains(panel.open) : !root.classList.contains(panel.off);
  }
  function sync() {
    toggles.forEach(function (t) { t.setAttribute("aria-expanded", shown(t.getAttribute("data-panel-toggle")) ? "true" : "false"); });
    var anyOpen = Object.keys(PANELS).some(function (name) { return sliding(PANELS[name]) && shown(name); });
    if (backdrop) { backdrop.hidden = !anyOpen; }
  }
  function focusables(el) {
    return Array.prototype.filter.call(el.querySelectorAll("a[href], button:not([disabled]), input, select, summary"),
      function (node) { return node.offsetParent !== null; });
  }
  function closeSliding(returnFocus) {
    Object.keys(PANELS).forEach(function (name) { app.classList.remove(PANELS[name].open); });
    sync();
    if (returnFocus && opener) { opener.focus(); }
    opener = null;
  }
  function toggle(name, button) {
    var panel = PANELS[name];
    if (!panel.el) { return; }
    if (sliding(panel)) {
      var open = !app.classList.contains(panel.open);
      closeSliding(false);
      if (open) {
        app.classList.add(panel.open);
        opener = button;
        sync();
        var first = panel.el.querySelector('[aria-current="page"]') || focusables(panel.el)[0];   // not the search box: no phone keyboard
        if (first) { first.focus({ preventScroll: true }); }
      }
      return;
    }
    var hide = !root.classList.contains(panel.off);
    root.classList.toggle(panel.off, hide);
    try { if (hide) { localStorage.setItem(panel.key, "off"); } else { localStorage.removeItem(panel.key); } } catch (e) { /* private mode */ }
    sync();
  }

  toggles.forEach(function (button) {
    button.setAttribute("role", "button");
    button.addEventListener("click", function (event) { event.preventDefault(); toggle(button.getAttribute("data-panel-toggle"), button); });
    button.addEventListener("keydown", function (event) {
      if (event.key === " ") { event.preventDefault(); toggle(button.getAttribute("data-panel-toggle"), button); }
    });
  });
  Array.prototype.forEach.call(app.querySelectorAll("[data-panel-close]"), function (link) {
    link.setAttribute("role", "button");
    link.addEventListener("click", function (event) { event.preventDefault(); closeSliding(true); });
  });
  if (backdrop) { backdrop.addEventListener("click", function () { closeSliding(true); }); }
  // Esc closes a sliding panel, unless a dialog or a ⋯ menu is open (captured before dialo.js closes the menu)
  window.addEventListener("keydown", function (event) {
    if (event.key !== "Escape" || document.querySelector("dialog[open], details.drop[open]")) { return; }
    if (app.classList.contains(PANELS.rail.open) || app.classList.contains(PANELS.context.open)) { closeSliding(true); }
  }, true);
  // A panel opened by its #link (as without script) opens the same way, then the address loses the #
  var wanted = { "#chat-rail": "rail", "#chat-context": "context" }[location.hash];
  if (wanted) {
    if (window.history && history.replaceState) { history.replaceState(null, "", location.pathname + location.search); }
    if (sliding(PANELS[wanted])) { toggle(wanted, app.querySelector('[data-panel-toggle="' + wanted + '"]')); }
  }
  var resized = 0;
  window.addEventListener("resize", function () {
    window.clearTimeout(resized);
    resized = window.setTimeout(function () {
      Object.keys(PANELS).forEach(function (name) { if (!sliding(PANELS[name])) { app.classList.remove(PANELS[name].open); } });
      sync();
    }, 120);
  });

  // ---- the chat list filters as you type (the search form still works without script) --------------------------------
  var find = app.querySelector("[data-chat-find]"), list = app.querySelector("[data-rail-list]");
  if (find && list) {
    var none = document.createElement("p");
    none.className = "rail-empty muted small";
    none.hidden = true;
    list.appendChild(none);
    find.addEventListener("input", function () {
      var wantedText = find.value.trim().toLowerCase(), any = false;
      Array.prototype.forEach.call(list.querySelectorAll("ul"), function (group) {
        var visible = 0;
        Array.prototype.forEach.call(group.querySelectorAll("[data-chat-item]"), function (item) {
          item.hidden = Boolean(wantedText) && (item.getAttribute("data-title") || "").indexOf(wantedText) === -1;
          visible += item.hidden ? 0 : 1;
        });
        group.hidden = !visible;
        var heading = group.previousElementSibling;
        if (heading && heading.classList.contains("rail-group")) { heading.hidden = !visible; }
        any = any || visible > 0;
      });
      none.textContent = "No chats match “" + find.value.trim() + "”.";
      none.hidden = any || !list.querySelector("[data-chat-item]");
    });
  }

  // ---- ⋯ menus in the scrolling list open beside their button, in full ------------------------------------------------
  if (list) {
    Array.prototype.forEach.call(list.querySelectorAll("details.chat-menu"), function (menu) {
      menu.addEventListener("toggle", function () {
        if (!menu.open) { return; }
        var panel = menu.querySelector(".panel"), at = menu.querySelector("summary").getBoundingClientRect();
        panel.style.left = "0px";                  // where 0,0 lands: the page's container may hold fixed boxes
        panel.style.top = "0px";
        var origin = panel.getBoundingClientRect(), width = panel.offsetWidth, height = panel.offsetHeight;
        var floor = app.getBoundingClientRect().left + 8;          // never under the side menu
        var left = Math.max(floor, Math.min(at.right - width, window.innerWidth - width - 8));
        var top = at.bottom + 6 + height > window.innerHeight - 8 ? Math.max(8, at.top - height - 6) : at.bottom + 6;
        panel.style.left = (left - origin.left) + "px";
        panel.style.top = (top - origin.top) + "px";
      });
    });
    list.addEventListener("scroll", function () {
      Array.prototype.forEach.call(list.querySelectorAll("details.chat-menu[open]"), function (menu) { menu.removeAttribute("open"); });
    }, { passive: true });
  }

  sync();
})();
