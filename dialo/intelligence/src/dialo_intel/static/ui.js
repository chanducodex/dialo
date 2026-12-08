// Dialo by Atlas Systems: the small behaviours every control shares (the look is vendor/basecoat/basecoat-dialo.css).
// No inline scripts; every page works without this file.
//   - A form being sent shows the Dialo loader (loader.js) on its button and refuses a second send until the page answers.
//   - Messages after a form can be closed; a success message closes itself after a few seconds, and is shown once: the
//     address loses ?message= / ?error= / ?sig=, so a refresh doesn't replay it.
//   - A form marked data-undo-action (data-undo-fields "a=1&b=2", data-undo-label) puts an Undo button on the success
//     message that follows it: it posts the reverse to that route. Only for actions the server can reverse exactly.
//   - A field the browser refuses (required, pattern, type) gets a red edge and a line saying why, under it.
//   - Icon-only buttons get a tooltip from their name.
//   - "⋯" menus: arrow keys move through the items, Esc closes and puts focus back on the button.
(function () {
  "use strict";
  var $ = function (selector, scope) { return Array.prototype.slice.call((scope || document).querySelectorAll(selector)); };

  // ---- busy buttons --------------------------------------------------------------------------------------------------
  // Every POST form, and GET forms marked data-busy; never a form marked data-no-busy or one that opens elsewhere
  // (downloads are links, not forms). Disabling waits a tick so the pressed button's name/value is still sent.
  var BUSY_FOR = 15000;          // if the page is still here after this (a file came back, say), the form is free again

  function sendsBusy(form) {
    if (!form || form.hasAttribute("data-no-busy") || form.target) { return false; }
    return (form.getAttribute("method") || "get").toLowerCase() === "post" || form.hasAttribute("data-busy");
  }

  function release(form) {
    delete form.dataset.sending;
    $("[data-busy-set]", form).forEach(function (button) {
      button.removeAttribute("aria-busy");
      button.removeAttribute("data-busy-set");
      if (button.hasAttribute("data-busy-disabled")) { button.disabled = false; button.removeAttribute("data-busy-disabled"); }
    });
  }

  document.addEventListener("submit", function (event) {
    var form = event.target;
    if (!sendsBusy(form)) { return; }
    if (form.dataset.sending === "true") { event.preventDefault(); return; }       // a second press
    var submitter = event.submitter || form.querySelector("button[type=submit], button:not([type]), input[type=submit]");
    window.setTimeout(function () {
      if (event.defaultPrevented) { return; }                                     // a confirm said no, or a script sends it
      form.dataset.sending = "true";
      rememberUndo(form);
      if (submitter && form.contains(submitter)) {
        submitter.setAttribute("aria-busy", "true");
        submitter.setAttribute("data-busy-set", "");
        if (!submitter.disabled) { submitter.disabled = true; submitter.setAttribute("data-busy-disabled", ""); }
      }
      window.setTimeout(function () { release(form); }, BUSY_FOR);
    }, 0);
  });
  // Back to a page from the browser's cache: its forms are free again
  window.addEventListener("pageshow", function (event) { if (event.persisted) { $("form[data-sending]").forEach(release); } });

  // ---- messages ------------------------------------------------------------------------------------------------------
  var STAY = 5000;               // a success message stays this long, longer while the pointer or focus is on it
  var STAY_UNDO = 10000;         // with an Undo button it stays longer
  var UNDO_KEY = "dialo-undo", UNDO_FRESH = 30000;

  // The banner lives in the address only to survive the redirect: take it out, so a refresh or a copied link is clean.
  (function forgetBanner() {
    var url = new URL(window.location.href), seen = false;
    ["message", "error", "sig"].forEach(function (key) { if (url.searchParams.has(key)) { url.searchParams.delete(key); seen = true; } });
    if (seen) { window.history.replaceState(window.history.state, "", url.pathname + url.search + url.hash); }
  })();

  // A form that can be undone leaves its reverse in sessionStorage for the next page to offer.
  function rememberUndo(form) {
    var action = form.getAttribute("data-undo-action");
    if (!action) { return; }
    try {
      window.sessionStorage.setItem(UNDO_KEY, JSON.stringify({ action: action, fields: form.getAttribute("data-undo-fields") || "",
        label: form.getAttribute("data-undo-label") || "Undo", at: Date.now() }));
    } catch (e) { /* private mode: no Undo, the action still happened */ }
  }

  function takeUndo() {
    var found = null;
    try {
      var raw = window.sessionStorage.getItem(UNDO_KEY);
      window.sessionStorage.removeItem(UNDO_KEY);                 // offered once, on the very next page
      found = raw ? JSON.parse(raw) : null;
    } catch (e) { found = null; }
    return found && found.action && Date.now() - found.at < UNDO_FRESH ? found : null;
  }

  function sendUndo(undo) {
    var form = document.createElement("form");
    form.method = "post";
    form.action = undo.action;
    form.hidden = true;
    new URLSearchParams(undo.fields).forEach(function (value, name) {
      var field = document.createElement("input");
      field.type = "hidden";
      field.name = name;
      field.value = value;
      form.appendChild(field);
    });
    document.body.appendChild(form);
    form.submit();
  }

  var undo = takeUndo();

  function dismiss(banner) {
    if (banner.classList.contains("leaving")) { return; }
    banner.classList.add("leaving");
    var gone = function () { if (banner.parentNode) { banner.parentNode.removeChild(banner); } };
    banner.addEventListener("animationend", gone, { once: true });
    window.setTimeout(gone, 400);
  }

  $(".content > .banner, .bare main > .banner, .banner.flash").forEach(function (banner) {
    var close = document.createElement("button");
    close.type = "button";
    close.className = "banner-close";
    close.setAttribute("aria-label", "Dismiss");
    close.addEventListener("click", function () { dismiss(banner); });
    banner.classList.add("dismissible");
    var offer = undo && banner.classList.contains("flash") ? undo : null;      // only after a success
    if (offer) {
      var back = document.createElement("button");
      back.type = "button";
      back.className = "banner-undo";
      back.textContent = offer.label;
      back.addEventListener("click", function () { back.disabled = true; sendUndo(offer); });
      banner.appendChild(back);
    }
    banner.appendChild(close);
    if (!banner.classList.contains("flash")) { return; }
    var timer = null;
    var wait = function () { window.clearTimeout(timer); timer = window.setTimeout(function () { dismiss(banner); }, offer ? STAY_UNDO : STAY); };
    var hold = function () { window.clearTimeout(timer); };
    banner.addEventListener("mouseenter", hold);
    banner.addEventListener("focusin", hold);
    banner.addEventListener("mouseleave", wait);
    banner.addEventListener("focusout", wait);
    wait();
  });

  // ---- inline validation ---------------------------------------------------------------------------------------------
  // The browser's own check (required, pattern, minlength, type=email...) still decides; this shows its answer under
  // the field instead of in a bubble. The chat composer keeps the bubble: its box has no room for a line under it.
  var serial = 0;

  function skipped(field) {
    return !field.form || field.form.hasAttribute("data-native-validation") || field.closest(".chat-form") !== null;
  }

  function anchor(field) {
    return field.closest(".input-group, .row, .askrow, .slash-input") || field;
  }

  function messageFor(field) {
    var id = field.getAttribute("data-error-id");
    return id ? document.getElementById(id) : null;
  }

  function showError(field) {
    var note = messageFor(field);
    if (!note) {
      serial += 1;
      note = document.createElement("p");
      note.id = "field-error-" + serial;
      note.className = "field-error";
      field.setAttribute("data-error-id", note.id);
      var place = anchor(field);
      place.parentNode.insertBefore(note, place.nextSibling);
      var described = (field.getAttribute("aria-describedby") || "").split(" ").filter(Boolean);
      described.push(note.id);
      field.setAttribute("aria-describedby", described.join(" "));
    }
    note.textContent = field.validationMessage;
    note.hidden = false;
    field.setAttribute("aria-invalid", "true");
  }

  function clearError(field) {
    if (field.getAttribute("aria-invalid") !== "true" || !field.validity || !field.validity.valid) { return; }
    field.removeAttribute("aria-invalid");
    var note = messageFor(field);
    if (note) { note.hidden = true; }
  }

  var firstBad = null;
  document.addEventListener("invalid", function (event) {
    var field = event.target;
    if (skipped(field)) { return; }
    event.preventDefault();
    showError(field);
    if (!firstBad) {
      firstBad = field;
      window.setTimeout(function () { if (firstBad) { firstBad.focus(); } firstBad = null; }, 0);
    }
  }, true);
  ["input", "change"].forEach(function (type) {
    document.addEventListener(type, function (event) {
      if (event.target && event.target.getAttribute) { clearError(event.target); }
    }, true);
  });

  // ---- tooltips on icon-only buttons ---------------------------------------------------------------------------------
  function hasText(el) { return (el.textContent || "").replace(/\s+/g, "") !== ""; }
  $(".iconbtn[aria-label], summary.btn[aria-label], .btn[aria-label]").forEach(function (el) {
    if (el.hasAttribute("data-tooltip") || hasText(el)) { return; }
    el.setAttribute("data-tooltip", el.getAttribute("title") || el.getAttribute("aria-label"));
    el.removeAttribute("title");                                  // one tooltip, not two
    if (el.closest(".top")) { el.setAttribute("data-side", "bottom"); }
    var box = el.getBoundingClientRect();                         // keep the tip on screen near either edge
    if (box.right > window.innerWidth - 140) { el.setAttribute("data-align", "end"); }
    else if (box.left < 140) { el.setAttribute("data-align", "start"); }
  });

  // ---- "⋯" menus: keyboard -----------------------------------------------------------------------------------------
  function items(menu) {
    return $(".panel a[href], .panel button:not([disabled]), .panel input:not([type=hidden])", menu).filter(function (el) {
      return el.offsetParent !== null;
    });
  }

  document.addEventListener("keydown", function (event) {
    var menu = document.activeElement && document.activeElement.closest ? document.activeElement.closest("details.drop") : null;
    if (!menu) { return; }
    var summary = menu.querySelector(":scope > summary");
    if (event.key === "Escape" && menu.open) {
      if (summary) { summary.focus(); }
      return;                                                     // dialo.js closes it
    }
    if (!/^(ArrowDown|ArrowUp|Home|End)$/.test(event.key)) { return; }
    if (document.activeElement.tagName === "INPUT" && /^(Home|End)$/.test(event.key)) { return; }
    if (document.activeElement === summary && !menu.open) {
      if (event.key !== "ArrowDown") { return; }
      menu.open = true;
    }
    var list = items(menu);
    if (!list.length) { return; }
    var at = document.activeElement === summary ? -1 : list.indexOf(document.activeElement);
    var next = event.key === "Home" ? 0 : event.key === "End" ? list.length - 1
      : event.key === "ArrowDown" ? (at + 1) % list.length : (at - 1 + list.length) % list.length;
    event.preventDefault();
    list[next].focus();
  }, true);                       // before dialo.js closes the menu on Esc, so focus can go back to its button
})();
