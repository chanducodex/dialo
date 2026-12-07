// Runs before the page paints: pick light or dark (saved choice, else the system's) and mark that script is on.
(function () {
  "use strict";
  var root = document.documentElement, saved = null;
  try { saved = localStorage.getItem("dialo-theme"); } catch (e) { saved = null; }
  var dark = saved ? saved === "dark" : window.matchMedia && window.matchMedia("(prefers-color-scheme: dark)").matches;
  root.setAttribute("data-theme", dark ? "dark" : "light");
  root.classList.add("js");
})();
