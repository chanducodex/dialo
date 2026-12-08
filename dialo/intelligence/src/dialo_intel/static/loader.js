// Dialo by Atlas Systems: the loader for scripts. No inline scripts or handlers (CSP: script-src 'self').
//   DialoLoader.node(size, label, text)  -> the same markup as the loader() macro in templates/_loader.html:
//       size "sm" | "md" | "lg" (default "md"); label is said to screen readers (role="status"); text=true shows it too.
//       With no label the loader is decorative (aria-hidden), for a button that already says what it is doing.
//   Also: a button (or menu item) that gets aria-busy="true" shows a small loader before its text, and loses it when
//   the busy state ends; and a form marked data-loading-panel="<id>" reveals that panel (a .loading-panel) when it is sent.
(function () {
  "use strict";
  var SIZES = { sm: 1, md: 1, lg: 1 };

  // The drawing exists once, in templates/_loader.html; base.html renders it into this template. If a page has no
  // template (it can't happen on a Dialo page), a plain text label still works.
  function drawing() {
    var tpl = document.getElementById("dialo-loader-template");
    return tpl && tpl.content ? tpl.content.querySelector(".dl-mark") : null;
  }

  function node(size, label, text) {
    var wrap = document.createElement("span");
    wrap.className = "dialo-loader dl-" + (SIZES[size] ? size : "md") + (label && text ? " dl-with-text" : "");
    var mark = drawing();
    if (mark) { wrap.appendChild(mark.cloneNode(true)); }
    if (label) {
      wrap.setAttribute("role", "status");
      var words = document.createElement("span");
      words.className = text ? "dl-text" : "dl-sr";
      words.textContent = label;                 // textContent: a label is never markup
      wrap.appendChild(words);
    } else {
      wrap.setAttribute("aria-hidden", "true");
    }
    return wrap;
  }

  // ---- busy buttons: ui.js sets aria-busy while a form is sent; the loader shows beside the button's text ---------------
  var MARK = "data-dl-busy";
  function busyHost(el) { return el && el.nodeType === 1 && (el.matches("button, summary, .btn") ? el : null); }

  function sync(el) {
    var host = busyHost(el);
    if (!host) { return; }
    var mine = host.querySelector(":scope > [" + MARK + "]");
    if (host.getAttribute("aria-busy") === "true") {
      if (!mine) {
        var spot = node("sm");
        spot.setAttribute(MARK, "");
        host.insertBefore(spot, host.firstChild);
      }
    } else if (mine) {
      host.removeChild(mine);
    }
  }

  function watch() {
    Array.prototype.forEach.call(document.querySelectorAll("[aria-busy='true']"), sync);
    new MutationObserver(function (records) {
      records.forEach(function (record) { sync(record.target); });
    }).observe(document.documentElement, { attributes: true, attributeFilter: ["aria-busy"], subtree: true });
  }

  // ---- a form that waits on something slow shows its loading panel when it is sent -----------------------------------
  document.addEventListener("submit", function (event) {
    var form = event.target, id = form && form.getAttribute && form.getAttribute("data-loading-panel");
    if (!id) { return; }
    window.setTimeout(function () {
      if (event.defaultPrevented) { return; }
      var panel = document.getElementById(id);
      if (panel) { panel.hidden = false; panel.setAttribute("data-dl-shown", ""); }
    }, 0);
  });
  // Back to a page from the browser's cache: nothing is loading any more
  window.addEventListener("pageshow", function (event) {
    if (!event.persisted) { return; }
    Array.prototype.forEach.call(document.querySelectorAll("[data-dl-shown]"), function (p) {
      p.hidden = true; p.removeAttribute("data-dl-shown");
    });
  });

  window.DialoLoader = { node: node };
  if (document.readyState === "loading") { document.addEventListener("DOMContentLoaded", watch); } else { watch(); }
})();
