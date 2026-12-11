// Runs before the page paints: pick light or dark (saved choice, else the system's), mark that script is on, and
// put the side menu in its saved shape (icons only after Ctrl+B; "More" open or folded) and Chat's side panels in
// theirs (shown or hidden), so nothing jumps on load.
(function () {
  "use strict";
  var root = document.documentElement, saved = null, side = null, more = null, rail = null, context = null;
  try {
    saved = localStorage.getItem("dialo-theme");
    side = localStorage.getItem("dialo-side");
    more = localStorage.getItem("dialo-more");
    rail = localStorage.getItem("dialo-chat-rail");             // Chat's panels, when hidden on a wide screen
    context = localStorage.getItem("dialo-chat-context");
  } catch (e) { saved = null; }
  if (rail === "off") { root.classList.add("chat-rail-off"); }
  if (context === "off") { root.classList.add("chat-context-off"); }
  var dark = saved ? saved === "dark" : window.matchMedia && window.matchMedia("(prefers-color-scheme: dark)").matches;
  root.setAttribute("data-theme", dark ? "dark" : "light");
  root.classList.add("js");
  if (side === "collapsed") { root.classList.add("side-collapsed"); }
  if (more === "open") { root.classList.add("more-open"); }
})();

// Times on Dialo's pages are printed in the reader's own time zone: tell the server which one this browser is in.
(function () {
  "use strict";
  try {
    var zone = Intl.DateTimeFormat().resolvedOptions().timeZone;
    if (!zone || zone.length > 64 || !/^[A-Za-z][A-Za-z0-9_+\-]*(\/[A-Za-z0-9_+\-]+){0,2}$/.test(zone)) { return; }
    var current = (document.cookie.match(/(?:^|; )dialo_tz=([^;]*)/) || [])[1];
    if (current && decodeURIComponent(current) === zone) { return; }
    document.cookie = "dialo_tz=" + encodeURIComponent(zone) + "; Path=/; Max-Age=31536000; SameSite=Lax" +
      (location.protocol === "https:" ? "; Secure" : "");
  } catch (e) { /* no Intl or no cookies: the server's zone is used */ }
})();
