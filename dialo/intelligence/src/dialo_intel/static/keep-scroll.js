/* Links and filters that reload the same page (sorting a table, picking a period, the next page of results)
   keep the reader where they were instead of jumping to the top. The position is kept for one navigation,
   for the same path only, and only for a few seconds; links to a #section still go to that section. */
(function () {
  "use strict";

  var KEY = "dialo.keep-scroll";
  var FRESH_MS = 15000;

  function save() {
    try {
      sessionStorage.setItem(KEY, JSON.stringify({ path: location.pathname, y: window.scrollY, at: Date.now() }));
    } catch (e) { /* private browsing: the page simply opens at the top */ }
  }

  function plainClick(event) {
    return !event.defaultPrevented && event.button === 0 && !event.metaKey && !event.ctrlKey && !event.shiftKey &&
      !event.altKey;
  }

  document.addEventListener("click", function (event) {
    var link = plainClick(event) && event.target.closest && event.target.closest("a[href]");
    if (!link || link.target || link.hasAttribute("download")) { return; }
    var url = new URL(link.getAttribute("href"), location.href);
    if (url.origin === location.origin && url.pathname === location.pathname && !url.hash && url.search !== location.search) {
      save();
    }
  });

  document.addEventListener("submit", function (event) {
    var form = event.target;
    if ((form.getAttribute("method") || "get").toLowerCase() !== "get") { return; }
    var url = new URL(form.getAttribute("action") || location.href, location.href);
    if (url.pathname === location.pathname) { save(); }
  });

  // filters that submit themselves on change (form.submit() fires no submit event)
  document.addEventListener("change", function (event) {
    if (event.target.closest && event.target.closest("form[data-autosubmit]")) { save(); }
  }, true);

  function restore() {
    var saved = null;
    try {
      saved = JSON.parse(sessionStorage.getItem(KEY) || "null");
      sessionStorage.removeItem(KEY);
    } catch (e) { return; }
    if (!saved || saved.path !== location.pathname || location.hash || Date.now() - saved.at > FRESH_MS) { return; }
    window.scrollTo(0, saved.y);
    window.addEventListener("load", function () {
      if (Math.abs(window.scrollY - saved.y) > 4) { window.scrollTo(0, saved.y); }
    }, { once: true });
  }

  restore();
}());
