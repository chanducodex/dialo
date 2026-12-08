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
