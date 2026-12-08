// Dialo by Atlas Systems: Basecoat UI's Select, Dropdown Menu and Popover (static/vendor/basecoat/js) on Dialo's pages.
// The server still sends plain HTML, so every page works without scripts: a <select> stays a <select>, a menu opens as
// a <details>. With scripts, each becomes Basecoat's component:
//   <select>                              -> Basecoat Select. The real <select> stays in the form, hidden, and gets every
//                                            change (so it submits as before and its "change" listeners still run).
//                                            <select data-native> keeps the browser's own list.
//   <details class="drop ...">            -> Basecoat Dropdown Menu: links and buttons become menu items (arrow keys,
//                                            Home/End, type-ahead, Esc, a click outside closes it).
//   <details class="drop quickjoin">      -> Basecoat Popover: a panel with a form in it.
// data-native on a <select> or a <details class="drop"> keeps it as it is. Chat keeps its own controls unless one opts
// in (data-ui-select on a select there, data-ui-menu on a menu).
(function () {
  "use strict";
  var SVG = "http://www.w3.org/2000/svg";
  var serial = 0;
  var $ = function (selector, scope) { return Array.prototype.slice.call((scope || document).querySelectorAll(selector)); };

  function nextId(prefix) { serial += 1; return prefix + "-" + serial; }

  function chevron() {
    var svg = document.createElementNS(SVG, "svg"), path = document.createElementNS(SVG, "path");
    svg.setAttribute("viewBox", "0 0 24 24");
    svg.setAttribute("fill", "none");
    svg.setAttribute("stroke", "currentColor");
    svg.setAttribute("stroke-width", "2");
    svg.setAttribute("stroke-linecap", "round");
    svg.setAttribute("stroke-linejoin", "round");
    svg.setAttribute("aria-hidden", "true");
    svg.setAttribute("class", "lucide");
    path.setAttribute("d", "m6 9 6 6 6-6");                     // Lucide "chevron-down"
    svg.appendChild(path);
    return svg;
  }

  // ---- Select -------------------------------------------------------------------------------------------------------
  function nameOf(native) {
    if (native.getAttribute("aria-label")) { return native.getAttribute("aria-label"); }
    var label = native.labels && native.labels[0];
    if (!label) { return ""; }
    var copy = label.cloneNode(true);
    $("select, .select, .field-error, .help, .field-help", copy).forEach(function (node) { node.remove(); });
    return copy.textContent.replace(/\s+/g, " ").trim();
  }

  function fill(native, listbox, id) {
    var count = 0;
    function option(source) {
      count += 1;
      var item = document.createElement("div");
      item.id = id + "-option-" + count;
      item.setAttribute("role", "option");
      item.setAttribute("data-value", source.value);
      item.textContent = source.text;
      if (source.selected) { item.setAttribute("aria-selected", "true"); }
      if (source.disabled) { item.setAttribute("aria-disabled", "true"); }
      return item;
    }
    listbox.replaceChildren();
    Array.prototype.forEach.call(native.children, function (child) {
      if (child.tagName === "OPTGROUP") {
        var group = document.createElement("div"), head = document.createElement("div");
        group.setAttribute("role", "group");
        head.setAttribute("role", "heading");
        head.id = id + "-group-" + count;
        head.textContent = child.label;
        group.setAttribute("aria-labelledby", head.id);
        group.appendChild(head);
        Array.prototype.forEach.call(child.children, function (source) { group.appendChild(option(source)); });
        listbox.appendChild(group);
      } else if (child.tagName === "OPTION") {
        listbox.appendChild(option(child));
      }
    });
  }

  function upgradeSelect(native) {
    if (native.multiple || native.size > 1 || native.hasAttribute("data-native") || native.dataset.uiSelect === "done") { return; }
    if (native.closest(".chat-page") && !native.hasAttribute("data-ui-select")) { return; }
    var id = nextId("ui-select");
    var root = document.createElement("div"), trigger = document.createElement("button");
    var shown = document.createElement("span"), name = document.createElement("span");
    var popover = document.createElement("div"), listbox = document.createElement("div"), store = document.createElement("input");
    var style = window.getComputedStyle(native);
    var parent = native.parentElement;
    var stretched = parent && native.offsetWidth >= parent.clientWidth - 2 && style.display !== "inline-block";

    root.className = "select" + (stretched ? " fill" : "");
    root.id = id;
    if (native.getAttribute("style")) { root.setAttribute("style", native.getAttribute("style")); }
    if (style.marginTop !== "0px") { root.style.marginTop = style.marginTop; }
    if (!stretched && native.offsetWidth) { trigger.style.minWidth = native.offsetWidth + "px"; }   // no jump on change

    name.id = id + "-name";
    name.className = "sr-only";
    name.textContent = nameOf(native);
    shown.id = id + "-value";
    trigger.type = "button";
    trigger.id = id + "-trigger";
    trigger.setAttribute("aria-haspopup", "listbox");
    trigger.setAttribute("aria-expanded", "false");
    trigger.setAttribute("aria-controls", id + "-listbox");
    trigger.setAttribute("aria-labelledby", (name.textContent ? name.id + " " : "") + shown.id);
    trigger.disabled = native.disabled;
    trigger.appendChild(shown);
    trigger.appendChild(chevron());

    popover.id = id + "-popover";
    popover.setAttribute("data-popover", "");
    popover.setAttribute("aria-hidden", "true");
    listbox.id = id + "-listbox";
    listbox.setAttribute("role", "listbox");
    listbox.setAttribute("aria-orientation", "vertical");
    if (name.textContent) { listbox.setAttribute("aria-labelledby", name.id); }
    fill(native, listbox, id);
    popover.appendChild(listbox);
    store.type = "hidden";                                     // Basecoat keeps its value here; it has no name, so
    store.value = native.value;                                // only the real <select> is sent

    root.appendChild(name);
    root.appendChild(trigger);
    root.appendChild(popover);
    root.appendChild(store);
    native.parentNode.insertBefore(root, native);
    native.hidden = true;
    native.dataset.uiSelect = "done";
    native.setAttribute("data-ui-trigger", trigger.id);

    var quiet = false;
    // Basecoat -> the real <select>
    root.addEventListener("change", function (event) {
      if (event.target !== root) { return; }
      event.stopPropagation();                                  // the real <select> announces it instead
      var value = event.detail && event.detail.value !== undefined ? String(event.detail.value) : store.value;
      if (native.value === value) { return; }
      native.value = value;
      quiet = true;
      native.dispatchEvent(new Event("input", { bubbles: true }));
      native.dispatchEvent(new Event("change", { bubbles: true }));
      quiet = false;
    });
    // the real <select> -> Basecoat, when a script changes its options or value
    function pull(rebuild) {
      if (rebuild) { fill(native, listbox, id); }
      trigger.disabled = native.disabled;
      store.value = native.value;
      if (typeof root.refresh === "function") { root.refresh(); }
    }
    native.addEventListener("change", function () { if (!quiet) { pull(false); } });
    new MutationObserver(function () { pull(true); })
      .observe(native, { childList: true, subtree: true, attributes: true, attributeFilter: ["disabled", "label"] });
    trigger.addEventListener("pointerdown", function () { if (store.value !== native.value) { pull(false); } }, true);
    trigger.addEventListener("keydown", function () { if (store.value !== native.value) { pull(false); } }, true);
    if (native.form) { native.form.addEventListener("reset", function () { window.setTimeout(function () { pull(false); }, 0); }); }
    // the label still opens it
    $("label[for='" + (native.id || "\u0000") + "']").concat(native.labels ? Array.prototype.slice.call(native.labels) : [])
      .forEach(function (label) {
        label.addEventListener("click", function (event) {
          if (root.contains(event.target)) { return; }
          event.preventDefault();
          trigger.focus();
        });
      });
  }

  // ---- Dropdown Menu and Popover -------------------------------------------------------------------------------------
  function triggerFrom(summary) {
    var button = document.createElement("button");
    button.type = "button";
    Array.prototype.forEach.call(summary.attributes, function (attr) { button.setAttribute(attr.name, attr.value); });
    while (summary.firstChild) { button.appendChild(summary.firstChild); }
    return button;
  }

  function upgradeMenu(details) {
    var summary = details.querySelector(":scope > summary"), panel = details.querySelector(":scope > .panel");
    if (!summary || !panel) { return; }
    var id = details.id || nextId("ui-menu");
    var root = document.createElement("div"), trigger = triggerFrom(summary), menu = document.createElement("div");
    root.className = details.className + " dropdown-menu";
    root.id = id;
    trigger.id = id + "-trigger";
    trigger.setAttribute("aria-haspopup", "menu");
    trigger.setAttribute("aria-expanded", "false");
    trigger.setAttribute("aria-controls", id + "-menu");
    panel.id = id + "-popover";
    panel.setAttribute("data-popover", "");
    panel.setAttribute("aria-hidden", "true");
    if (!panel.classList.contains("panel-left")) { panel.setAttribute("data-align", "end"); }
    menu.id = id + "-menu";
    menu.setAttribute("role", "menu");
    menu.setAttribute("aria-labelledby", trigger.id);

    // Items in order; a .menu-label starts a group, <hr> separates. Anything else (the profile's name card) stays
    // above the menu, outside it.
    var group = menu, before = [];
    Array.prototype.slice.call(panel.childNodes).forEach(function (node) {
      if (node.nodeType !== 1) { return; }                      // the whitespace between tags
      if (node.classList.contains("menu-label")) {
        group = document.createElement("div");
        group.setAttribute("role", "group");
        node.setAttribute("role", "heading");
        node.id = node.id || nextId("ui-menu-label");
        group.setAttribute("aria-labelledby", node.id);
        group.appendChild(node);
        menu.appendChild(group);
        return;
      }
      if (node.tagName === "HR") {
        node.setAttribute("role", "separator");
        menu.appendChild(node);
        group = menu;
        return;
      }
      var items = node.matches("a[href], button") ? [node] : $("a[href], button", node);
      if (!items.length) {
        if (group === menu && !menu.childNodes.length) { before.push(node); } else { group.appendChild(node); }
        return;
      }
      if (node.tagName === "FORM") { node.setAttribute("role", "none"); }
      items.forEach(function (item) {
        item.setAttribute("role", "menuitem");
        item.id = item.id || nextId("ui-menu-item");
        if (item.disabled) { item.setAttribute("aria-disabled", "true"); }
      });
      group.appendChild(node);
    });
    panel.replaceChildren();
    before.forEach(function (node) { panel.appendChild(node); });
    panel.appendChild(menu);
    root.appendChild(trigger);
    root.appendChild(panel);
    details.replaceWith(root);
  }

  function upgradePopover(details) {
    var summary = details.querySelector(":scope > summary"), panel = details.querySelector(":scope > .panel");
    if (!summary || !panel) { return; }
    var id = details.id || nextId("ui-popover");
    var root = document.createElement("div"), trigger = triggerFrom(summary);
    root.className = details.className + " popover";
    root.id = id;
    trigger.id = id + "-trigger";
    trigger.setAttribute("aria-expanded", "false");
    trigger.setAttribute("aria-controls", id + "-popover");
    panel.id = id + "-popover";
    panel.setAttribute("data-popover", "");
    panel.setAttribute("aria-hidden", "true");
    panel.setAttribute("data-align", "end");
    root.appendChild(trigger);
    root.appendChild(panel);
    details.replaceWith(root);
  }

  function wanted(details) {
    return !details.hasAttribute("data-native") && (!details.closest(".chat-page") || details.hasAttribute("data-ui-menu"));
  }

  function upgrade(scope) {
    $("details.drop", scope).filter(wanted).forEach(function (details) {
      if (details.classList.contains("quickjoin")) { upgradePopover(details); } else { upgradeMenu(details); }
    });
    $("select", scope).forEach(upgradeSelect);
  }

  upgrade(document);
  // Parts of a page that are replaced in place (live meeting pages) get the same treatment
  document.addEventListener("dialo:live-updated", function () { upgrade(document); });
  window.dialoUpgrade = upgrade;                                // for a script that adds markup of its own
})();
