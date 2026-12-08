/* Workspace file tree: filter as you type (Enter searches inside notes on the server), folders remember being
   folded, "/" jumps to search, Esc clears it, arrow down moves into the files, and the open file stays in view.
   Plain forms and links do all the work without this script. */
(function () {
  "use strict";

  var tree = document.querySelector("[data-ws-tree]");
  var input = document.querySelector("[data-ws-filter]");
  var hint = document.querySelector("[data-ws-hint]");
  var STORE = "dialo.ws.folders." + (tree ? tree.getAttribute("data-ws-slug") || "personal" : "");
  var filtering = false;
  var openBefore = [];

  function saved() {
    try { return JSON.parse(localStorage.getItem(STORE) || "{}") || {}; } catch (e) { return {}; }
  }

  function remember(path, open) {
    var next = Object.assign({}, saved());
    next[path] = open;
    try { localStorage.setItem(STORE, JSON.stringify(next)); } catch (e) { /* private browsing: nothing kept */ }
  }

  function folders() { return tree ? Array.prototype.slice.call(tree.querySelectorAll("details[data-path]")) : []; }
  function items() { return tree ? Array.prototype.slice.call(tree.querySelectorAll("li[data-find]")) : []; }

  function restoreFolders() {
    var state = saved();
    folders().forEach(function (details) {
      var path = details.getAttribute("data-path");
      if (!details.querySelector("a[aria-current]") && Object.prototype.hasOwnProperty.call(state, path)) {
        details.open = state[path];
      }
      details.addEventListener("toggle", function () { if (!filtering) { remember(path, details.open); } });
    });
  }

  function keepCurrentInView() {
    var current = tree && tree.querySelector("a[aria-current]");
    var box = tree && tree.closest(".ws-tree");
    if (!current || !box || box.scrollHeight <= box.clientHeight) { return; }
    var top = current.getBoundingClientRect().top - box.getBoundingClientRect().top + box.scrollTop;
    if (top < box.scrollTop || top > box.scrollTop + box.clientHeight - 40) { box.scrollTop = top - box.clientHeight / 3; }
  }

  function label(li) { return li.querySelector(":scope > a .wt-name, :scope > details > summary .wt-name"); }

  function highlight(name, words) {
    if (!name) { return; }
    var text = name.getAttribute("data-label") || name.textContent;
    name.setAttribute("data-label", text);
    name.textContent = "";
    if (!words.length) { name.textContent = text; return; }
    var pattern = new RegExp(words.map(function (w) { return w.replace(/[.*+?^${}()|[\]\\]/g, "\\$&"); }).join("|"), "gi");
    var last = 0;
    text.replace(pattern, function (match, at) {
      name.appendChild(document.createTextNode(text.slice(last, at)));
      var mark = document.createElement("mark");
      mark.textContent = match;
      name.appendChild(mark);
      last = at + match.length;
      return match;
    });
    name.appendChild(document.createTextNode(text.slice(last)));
  }

  function ancestors(li) {
    var found = [];
    var folder = li.parentElement && li.parentElement.closest("li.wt-folder");
    while (folder) { found.push(folder); folder = folder.parentElement && folder.parentElement.closest("li.wt-folder"); }
    return found;
  }

  function say(text) {
    if (!hint) { return; }
    hint.hidden = !text;
    hint.textContent = text;
  }

  function clearFilter() {
    if (!filtering) { return; }
    items().forEach(function (li) { li.hidden = false; highlight(label(li), []); });
    openBefore.forEach(function (pair) { pair[0].open = pair[1]; });
    filtering = false;
    say("");
  }

  function filter(query) {
    var words = query.toLowerCase().split(/\s+/).filter(Boolean);
    if (!tree) { return; }
    if (!words.length) { clearFilter(); return; }
    if (!filtering) { openBefore = folders().map(function (d) { return [d, d.open]; }); filtering = true; }
    var all = items();
    var direct = all.filter(function (li) {
      var text = li.getAttribute("data-find") || "";
      return words.every(function (w) { return text.indexOf(w) >= 0; });
    });
    var shownFiles = 0;
    all.forEach(function (li) {
      var hit = direct.indexOf(li) >= 0;
      var underHit = ancestors(li).some(function (a) { return direct.indexOf(a) >= 0; });
      var isFolder = li.classList.contains("wt-folder");
      var holdsHit = isFolder && direct.some(function (d) { return d !== li && li.contains(d); });
      li.hidden = !(hit || underHit || holdsHit);
      highlight(label(li), hit ? words : []);
      if (isFolder && !li.hidden) { li.querySelector(":scope > details").open = true; }
      if (!isFolder && !li.hidden) { shownFiles += 1; }
    });
    say(shownFiles
      ? shownFiles + (shownFiles === 1 ? " file matches" : " files match") + " by name. Press Enter to search inside notes too."
      : "No file names match. Press Enter to search inside your notes.");
  }

  function firstVisible() {
    var root = tree || document.querySelector(".ws-results");
    if (!root) { return null; }
    var links = root.querySelectorAll("a, summary");
    for (var i = 0; i < links.length; i += 1) {
      if (links[i].offsetParent !== null) { return links[i]; }
    }
    return null;
  }

  function typingSomewhere(target) {
    return target && (target.isContentEditable || /^(INPUT|TEXTAREA|SELECT)$/.test(target.tagName));
  }

  function wireSearch() {
    if (!input) { return; }
    input.addEventListener("input", function () { filter(input.value); });
    input.addEventListener("keydown", function (event) {
      if (event.key === "Escape") {
        if (input.value) { event.preventDefault(); input.value = ""; filter(""); } else { input.blur(); }
      } else if (event.key === "ArrowDown") {
        var first = firstVisible();
        if (first) { event.preventDefault(); first.focus(); }
      }
    });
    document.addEventListener("keydown", function (event) {
      if (event.key !== "/" || event.ctrlKey || event.metaKey || event.altKey || typingSomewhere(event.target)) { return; }
      event.preventDefault();
      input.focus();
      input.select();
    });
  }

  function wireCopy() {
    Array.prototype.forEach.call(document.querySelectorAll("[data-ws-copy]"), function (button) {
      button.addEventListener("click", function () {
        if (!navigator.clipboard) { return; }
        navigator.clipboard.writeText(button.getAttribute("data-ws-copy")).then(function () {
          var status = button.querySelector(".ws-copied");
          button.classList.add("done");
          if (status) { status.textContent = "Path copied"; }
          window.setTimeout(function () {
            button.classList.remove("done");
            if (status) { status.textContent = ""; }
          }, 1600);
        });
      });
    });
  }

  // ---- New file / New folder: the dialog ---------------------------------------------------------------
  var dialog = document.querySelector("[data-ws-dialog]");
  var NOTE_HINT = "A markdown note (.md) unless the name ends in .txt, .csv or .json.";
  var FOLDER_HINT = "Made with an Overview note inside.";

  function storedName(typed, kind) {
    var parts = typed.trim().replace(/^\/+|\/+$/g, "").split("/").map(function (part) {
      var text = part.trim().replace(/\s+/g, " ");
      return /\s/.test(text) ? text.toLowerCase().replace(/ /g, "-") : text;
    }).filter(Boolean);
    if (!parts.length) { return ""; }
    if (kind === "folder") { return parts.map(function (p) { return p.toLowerCase(); }).join("/") + "/"; }
    var last = parts[parts.length - 1];
    if (!/\.(md|markdown|txt|csv|json)$/i.test(last)) { parts[parts.length - 1] = last + ".md"; }
    return parts.map(function (p, i) { return i < parts.length - 1 ? p.toLowerCase() : p; }).join("/");
  }

  function previewName() {
    if (!dialog) { return; }
    var kind = dialog.querySelector("[data-ws-kind]").value;
    var name = storedName(dialog.querySelector("[data-ws-name]").value, kind);
    var folder = dialog.querySelector("[data-ws-folder]").value;
    var saved = dialog.querySelector("[data-ws-saved]");
    saved.textContent = name ? "Saved as " + (folder ? folder + "/" : "") + name : (kind === "folder" ? FOLDER_HINT : NOTE_HINT);
  }

  function openDialog(kind, folder, opener) {
    if (!dialog || typeof dialog.showModal !== "function") { return false; }
    var isFolder = kind === "folder";
    var select = dialog.querySelector("[data-ws-folder]");
    var name = dialog.querySelector("[data-ws-name]");
    dialog.querySelector("[data-ws-kind]").value = isFolder ? "folder" : "file";
    dialog.querySelector("[data-ws-title]").textContent = isFolder ? "New folder" : "New file";
    dialog.querySelector("[data-ws-name-label]").textContent = isFolder ? "Folder name" : "Name";
    dialog.querySelector("[data-ws-content]").hidden = isFolder;
    name.placeholder = isFolder ? "e.g. Prospects" : "e.g. Jane Doe";
    if (Array.prototype.some.call(select.options, function (o) { return o.value === folder; })) { select.value = folder; }
    select.dispatchEvent(new Event("change", { bubbles: true }));       // lets an enhanced select redraw
    var error = dialog.querySelector(".ws-dialog-error");
    if (error) { error.remove(); }
    dialog.returnFocus = opener || null;
    if (dialog.open) { dialog.close(); }
    dialog.showModal();
    name.focus();
    name.select();
    previewName();
    return true;
  }

  function wireDialog() {
    if (!dialog) { return; }
    var form = dialog.querySelector("[data-ws-new-form]");
    if (dialog.hasAttribute("open") && typeof dialog.showModal === "function") {   // came back with a reason
      dialog.removeAttribute("open");
      dialog.showModal();
      dialog.querySelector("[data-ws-name]").focus();
    }
    Array.prototype.forEach.call(dialog.querySelectorAll("[data-ws-close]"), function (close) {
      close.addEventListener("click", function (event) { event.preventDefault(); dialog.close(); });
    });
    dialog.addEventListener("click", function (event) { if (event.target === dialog) { dialog.close(); } });
    dialog.addEventListener("close", function () {
      var back = dialog.returnFocus;
      if (back && document.contains(back)) { back.focus(); }
    });
    dialog.querySelector("[data-ws-name]").addEventListener("input", previewName);
    dialog.querySelector("[data-ws-folder]").addEventListener("change", previewName);
    form.addEventListener("submit", function () {
      var submit = form.querySelector("[data-ws-submit]");
      submit.disabled = true;
      submit.textContent = "Creating…";
      submit.setAttribute("aria-busy", "true");          // static/loader.js puts the Dialo loader beside the words
    });
    Array.prototype.forEach.call(document.querySelectorAll("[data-ws-new]"), function (link) {
      link.addEventListener("click", function (event) {
        if (openDialog(link.getAttribute("data-ws-new"), link.getAttribute("data-folder") || "", link)) {
          event.preventDefault();
        }
      });
    });
  }

  // ---- right-click menu on files and folders -------------------------------------------------------------
  var menu = document.querySelector("[data-ws-menu]");
  var target = null;

  function menuItems() {
    return Array.prototype.filter.call(menu.querySelectorAll("[role=menuitem]"), function (item) { return !item.hidden; });
  }

  function closeMenu(restore) {
    if (!menu || menu.hidden) { return; }
    menu.hidden = true;
    if (restore && target && target.row) { target.row.focus(); }
  }

  function showMenu(at, x, y) {
    target = at;
    Array.prototype.forEach.call(menu.querySelectorAll("[data-for]"), function (item) {
      item.hidden = item.getAttribute("data-for").split(" ").indexOf(at.kind) < 0;
    });
    menu.hidden = false;
    var width = menu.offsetWidth;
    var height = menu.offsetHeight;
    menu.style.left = Math.max(8, Math.min(x, window.innerWidth - width - 8)) + "px";
    menu.style.top = Math.max(8, Math.min(y, window.innerHeight - height - 8)) + "px";
    var first = menuItems()[0];
    if (first) { first.focus(); }
  }

  function targetOf(element) {
    var li = element && element.closest && element.closest("li.wt-folder, li.wt-file");
    if (!li || !tree.contains(li)) { return { kind: "root", folder: "", path: "", row: null }; }
    if (li.classList.contains("wt-folder")) {
      var details = li.querySelector(":scope > details");
      return { kind: "folder", folder: details.getAttribute("data-path"), path: details.getAttribute("data-path"),
               row: details.querySelector(":scope > summary"), details: details };
    }
    var path = li.getAttribute("data-path") || "";
    return { kind: "file", folder: path.indexOf("/") >= 0 ? path.slice(0, path.lastIndexOf("/")) : "", path: path,
             row: li.querySelector(":scope > a") };
  }

  function slugQuery() {
    var slug = tree ? tree.getAttribute("data-ws-slug") : "";
    return slug ? "&slug=" + encodeURIComponent(slug) : "";
  }

  function nameOf(chosen) {
    var label = chosen.row && chosen.row.querySelector(".wt-name");
    return label ? (label.getAttribute("data-label") || label.textContent) : chosen.path;
  }

  function flash(text) {
    say(text);
    window.setTimeout(function () { say(""); }, 1800);
  }

  function copy(text, done) {
    if (!navigator.clipboard) { return; }
    navigator.clipboard.writeText(text).then(function () { flash(done); });
  }

  // ---- find in folder: the search box keeps a folder until it's cleared
  var scope = null;

  function setScope(chosen) {
    var within = document.querySelector("[data-ws-within]");
    var chip = document.querySelector("[data-ws-scope]");
    if (!within || !chip || !input) { return; }
    scope = chosen && chosen.kind === "folder" ? chosen.details.closest("li.wt-folder") : null;
    within.value = scope ? chosen.path : "";
    within.disabled = !scope;
    chip.hidden = !scope;
    if (scope) { chip.querySelector("[data-ws-scope-name]").textContent = nameOf(chosen); }
    input.focus();
    filter(input.value);
  }

  // ---- rename and delete
  var renameBox = document.querySelector("[data-ws-rename]");
  var deleteBox = document.querySelector("[data-ws-delete]");

  function openRename(chosen) {
    if (!renameBox || typeof renameBox.showModal !== "function") { return; }
    var file = chosen.kind === "file";
    var stored = chosen.path.slice(chosen.path.lastIndexOf("/") + 1);
    var name = renameBox.querySelector("[data-ws-rname]");
    var folder = renameBox.querySelector("[data-ws-rfolder]");
    var parent = chosen.path.indexOf("/") >= 0 ? chosen.path.slice(0, chosen.path.lastIndexOf("/")) : "";
    renameBox.querySelector("[data-ws-source]").value = chosen.path;
    renameBox.querySelector("[data-ws-rkind]").value = chosen.kind;
    renameBox.querySelector("h2").textContent = file ? "Rename file" : "Rename folder";
    Array.prototype.forEach.call(folder.options, function (option) {   // a folder can't move into itself
      option.disabled = !file && (option.value === chosen.path || option.value.indexOf(chosen.path + "/") === 0);
    });
    folder.value = parent;
    folder.dispatchEvent(new Event("change", { bubbles: true }));
    name.value = stored;
    renameBox.returnFocus = chosen.row;
    renameBox.showModal();
    name.focus();
    var dot = file ? stored.lastIndexOf(".") : -1;          // like an editor: select the name, not its ending
    name.setSelectionRange(0, dot > 0 ? dot : stored.length);
    previewRename();
  }

  function previewRename() {
    var kind = renameBox.querySelector("[data-ws-rkind]").value;
    var source = renameBox.querySelector("[data-ws-source]").value;
    var typed = renameBox.querySelector("[data-ws-rname]").value;
    var folder = renameBox.querySelector("[data-ws-rfolder]").value;
    var name = storedName(typed, kind === "folder" ? "folder" : "file");
    if (kind === "file" && name && !/\.(md|markdown|txt|csv|json)$/i.test(typed.trim())) {
      var own = source.slice(source.lastIndexOf(".") + 1);
      name = name.replace(/\.md$/, "." + own);
    }
    renameBox.querySelector("[data-ws-rsaved]").textContent = name ? "Becomes " + (folder ? folder + "/" : "") +
      name.replace(/\/$/, "") : "";
  }

  function openDelete(chosen) {
    if (!deleteBox || typeof deleteBox.showModal !== "function") { return; }
    var folder = chosen.kind === "folder";
    var count = folder ? (chosen.row.querySelector(".wt-count") || {}).textContent : "";
    deleteBox.querySelector("[data-ws-dpath]").value = chosen.path;
    deleteBox.querySelector("[data-ws-dkind]").value = chosen.kind;
    deleteBox.querySelector("[data-ws-dtitle]").textContent = "Delete " + (folder ? "the folder " : "") + "“" + nameOf(chosen) + "”?";
    deleteBox.querySelector("[data-ws-dwhat]").textContent = (folder
      ? "The folder and the " + (count || "") + " file" + (count === "1" ? "" : "s") + " in it go"
      : "It goes") + " from the workspace now. It stays in the workspace's history, so it can be brought back.";
    deleteBox.returnFocus = chosen.row;
    deleteBox.showModal();
  }

  function wireSmallDialogs() {
    [renameBox, deleteBox].forEach(function (box) {
      if (!box) { return; }
      Array.prototype.forEach.call(box.querySelectorAll("[data-ws-close]"), function (close) {
        close.addEventListener("click", function () { box.close(); });
      });
      box.addEventListener("click", function (event) { if (event.target === box) { box.close(); } });
      box.addEventListener("close", function () {
        if (box.returnFocus && document.contains(box.returnFocus)) { box.returnFocus.focus(); }
      });
      box.querySelector("form").addEventListener("submit", function () {
        var submit = box.querySelector("[data-ws-submit]");
        submit.disabled = true;
        submit.textContent = box === deleteBox ? "Deleting…" : "Renaming…";
        submit.setAttribute("aria-busy", "true");
      });
    });
    if (renameBox) {
      renameBox.querySelector("[data-ws-rname]").addEventListener("input", previewRename);
      renameBox.querySelector("[data-ws-rfolder]").addEventListener("change", previewRename);
    }
  }

  function act(action, chosenTarget) {
    var chosen = chosenTarget || target;
    closeMenu(false);
    if (!chosen) { return; }
    var kindParam = chosen.kind === "folder" ? "&kind=folder" : "";
    if (action === "new-file" || action === "new-folder") {
      openDialog(action === "new-file" ? "file" : "folder", chosen.folder, chosen.row);
    } else if (action === "find") {
      setScope(chosen);
    } else if (action === "download" && chosen.path) {
      window.location.href = "/workspace/download?path=" + encodeURIComponent(chosen.path) + kindParam + slugQuery();
    } else if (action === "copy" && chosen.path) {
      copy(chosen.kind === "folder" ? chosen.path + "/" : chosen.path, "Path copied");
    } else if (action === "copy-link" && chosen.row) {
      copy(new URL(chosen.row.getAttribute("href"), location.href).href, "Link copied");
    } else if (action === "rename" && chosen.path) {
      openRename(chosen);
    } else if (action === "delete" && chosen.path) {
      openDelete(chosen);
    }
  }

  function wireShortcuts() {
    if (!tree) { return; }
    tree.addEventListener("keydown", function (event) {
      var at = targetOf(document.activeElement);
      if (!at.row) { return; }
      var action = event.key === "F2" ? "rename"
        : (event.key === "Delete" ? "delete"
          : (event.shiftKey && event.altKey && event.code === "KeyC" ? "copy"
            : (event.shiftKey && event.altKey && event.code === "KeyF" ? "find" : "")));
      if (!action || (action === "find" && at.kind !== "folder")) { return; }
      event.preventDefault();
      act(action, at);
    });
  }

  function wireMenu() {
    if (!menu || !tree) { return; }
    var box = tree.closest(".ws-tree") || tree;
    box.addEventListener("contextmenu", function (event) {
      if (event.target.closest("input, textarea, .ws-find")) { return; }
      event.preventDefault();
      showMenu(targetOf(event.target), event.clientX, event.clientY);
    });
    tree.addEventListener("keydown", function (event) {
      if (event.key !== "ContextMenu" && !(event.shiftKey && event.key === "F10")) { return; }
      var at = targetOf(document.activeElement);
      if (!at.row) { return; }
      event.preventDefault();
      var rect = at.row.getBoundingClientRect();
      showMenu(at, rect.left + 24, rect.bottom);
    });
    menu.addEventListener("click", function (event) {
      var item = event.target.closest("[data-act]");
      if (item) { act(item.getAttribute("data-act")); }
    });
    menu.addEventListener("keydown", function (event) {
      var items = menuItems();
      var at = items.indexOf(document.activeElement);
      if (event.key === "ArrowDown" || event.key === "ArrowUp") {
        event.preventDefault();
        var step = event.key === "ArrowDown" ? 1 : -1;
        items[(at + step + items.length) % items.length].focus();
      } else if (event.key === "Home" || event.key === "End") {
        event.preventDefault();
        items[event.key === "Home" ? 0 : items.length - 1].focus();
      } else if (event.key === "Escape" || event.key === "Tab") {
        event.preventDefault();
        closeMenu(true);
      }
    });
    document.addEventListener("mousedown", function (event) { if (!menu.contains(event.target)) { closeMenu(false); } });
    window.addEventListener("resize", function () { closeMenu(false); });
    document.addEventListener("scroll", function () { closeMenu(false); }, true);
  }

  function wireScopeChip() {
    var clear = document.querySelector("[data-ws-scope-clear]");
    if (!clear) { return; }
    clear.addEventListener("click", function (event) { event.preventDefault(); setScope(null); });
  }

  function wireFoldAll() {
    var button = document.querySelector("[data-ws-fold-all]");
    if (!button || !tree) { return; }
    button.hidden = false;
    button.addEventListener("click", function () {
      folders().forEach(function (d) { d.open = false; });
    });
  }

  function showTip() {
    var tip = document.querySelector("[data-ws-tip]");
    if (!tip || !tree) { return; }
    try {
      if (localStorage.getItem("dialo.ws.tip-seen")) { return; }
      localStorage.setItem("dialo.ws.tip-seen", "1");
    } catch (e) { return; }
    tip.hidden = false;
  }

  if (tree) { restoreFolders(); keepCurrentInView(); }
  wireSearch();
  wireCopy();
  wireDialog();
  wireSmallDialogs();
  wireMenu();
  wireShortcuts();
  wireFoldAll();
  wireScopeChip();
  showTip();
}());
