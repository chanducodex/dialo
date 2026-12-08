// Dialo by Atlas Systems: one confirm dialog for every destructive action, on every page.
//   <form data-confirm="Revoke this key? Anything using it stops working." data-confirm-title="Revoke API key?" data-confirm-action="Revoke">
//   <button data-confirm="..."> or <a data-confirm="..."> work the same way.
// Title: data-confirm-title (default "Are you sure?"). Body: the data-confirm text. The danger button says
// data-confirm-action (default "Delete"). Cancel has focus, Esc and a click on the backdrop close it, and focus goes
// back to what asked. Without script the form simply posts. Its look is Skills' dialog.modal (static/skills.css).
// No inline scripts (CSP script-src 'self'); whatever a page names goes in as text only.
(function () {
  "use strict";
  var dialog = null, parts = null, opener = null, onYes = null, pressedOutside = false, approved = [];

  function build() {
    dialog = document.createElement("dialog");
    dialog.className = "modal confirm-dialog";
    dialog.setAttribute("role", "alertdialog");
    dialog.setAttribute("aria-labelledby", "confirm-title");
    dialog.setAttribute("aria-describedby", "confirm-text");
    var body = document.createElement("div"), foot = document.createElement("div");
    body.className = "modal-body";
    foot.className = "modal-foot";
    var title = document.createElement("h2"), text = document.createElement("p");
    title.id = "confirm-title";
    text.id = "confirm-text";
    text.style.whiteSpace = "pre-line";
    var cancel = document.createElement("button"), yes = document.createElement("button");
    cancel.type = "button";
    cancel.className = "btn ghost";
    cancel.textContent = "Cancel";
    yes.type = "button";
    yes.className = "btn danger";
    body.appendChild(title);
    body.appendChild(text);
    foot.appendChild(cancel);
    foot.appendChild(yes);
    dialog.appendChild(body);
    dialog.appendChild(foot);
    document.body.appendChild(dialog);
    parts = { title: title, text: text, cancel: cancel, yes: yes };

    cancel.addEventListener("click", function () { dialog.close("cancel"); });
    yes.addEventListener("click", function () { dialog.close("yes"); });
    dialog.addEventListener("mousedown", function (event) { pressedOutside = event.target === dialog; });
    dialog.addEventListener("click", function (event) {
      if (event.target === dialog && pressedOutside) { dialog.close("cancel"); }    // the backdrop; the box has its own padding inside
    });
    // The page's shortcuts (g h, Ctrl K, ?) must not fire while a question is open
    dialog.addEventListener("keydown", function (event) { event.stopPropagation(); });
    dialog.addEventListener("close", function () {
      var yesPressed = dialog.returnValue === "yes", go = onYes, back = opener;
      dialog.returnValue = "";
      onYes = null;
      opener = null;
      if (yesPressed && go) { go(); return; }
      focusBack(back);
    });
  }

  // Focus goes to the control that asked; if a closed "⋯" menu hid it, to the button that opens that menu
  function focusBack(el) {
    if (!el || !document.body.contains(el)) { return; }
    var target = el;
    if (el.offsetParent === null) {
      var menu = el.closest("details");
      target = menu ? menu.querySelector("summary") || el : el;
    }
    if (target && target.focus) { target.focus(); }
  }

  function ask(trigger, source, proceed) {
    if (typeof HTMLDialogElement === "undefined" || typeof document.createElement("dialog").showModal !== "function") {
      proceed();                                                  // no dialog element: the action goes ahead as it always did
      return;
    }
    if (!dialog) { build(); }
    if (dialog.open) { return; }
    parts.title.textContent = source.getAttribute("data-confirm-title") || "Are you sure?";
    parts.text.textContent = source.getAttribute("data-confirm") || "";
    parts.yes.textContent = source.getAttribute("data-confirm-action") || "Delete";
    opener = trigger;
    onYes = proceed;
    dialog.showModal();
    dialog.setAttribute("aria-modal", "true");
    parts.cancel.focus();
  }

  function once(el) { var at = approved.indexOf(el); if (at < 0) { return false; } approved.splice(at, 1); return true; }

  // A button or link that asks. Capture phase: it goes before any script of the page that would act on the click.
  document.addEventListener("click", function (event) {
    var el = event.target && event.target.closest ? event.target.closest("button[data-confirm], a[data-confirm]") : null;
    if (!el || event.defaultPrevented || el.disabled) { return; }
    if (once(el)) { return; }                                     // asked and answered: let this click through
    event.preventDefault();
    event.stopPropagation();
    ask(el, el, function () { approved.push(el); el.click(); });
  }, true);

  // A form that asks, however it is sent (a button, Enter in a field, a script's requestSubmit).
  document.addEventListener("submit", function (event) {
    var form = event.target;
    if (!form || !form.matches || !form.matches("form[data-confirm]")) { return; }
    if (once(form)) { return; }
    var submitter = event.submitter;
    if (submitter && submitter.hasAttribute && submitter.hasAttribute("data-confirm")) { return; }   // its own question was asked on the click
    event.preventDefault();
    event.stopPropagation();
    ask(submitter || form, form, function () {
      approved.push(form);
      if (typeof form.requestSubmit === "function") { form.requestSubmit(submitter && submitter.form === form ? submitter : undefined); }
      else { form.submit(); }
    });
  }, true);
})();
