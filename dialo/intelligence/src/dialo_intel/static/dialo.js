// Dialo by Atlas Systems: the little behaviour the pages need (no inline scripts, so the CSP can forbid them).
(function () {
  "use strict";

  // Profile menu: close it when clicking elsewhere or pressing Escape.
  document.addEventListener("click", function (event) {
    document.querySelectorAll("details.profile[open]").forEach(function (menu) {
      if (!menu.contains(event.target)) { menu.removeAttribute("open"); }
    });
  });
  document.addEventListener("keydown", function (event) {
    if (event.key === "Escape") {
      document.querySelectorAll("details.profile[open]").forEach(function (menu) { menu.removeAttribute("open"); });
    }
  });

  // Copy buttons: <button data-copy="element-id">.
  document.querySelectorAll("[data-copy]").forEach(function (button) {
    button.addEventListener("click", function () {
      var source = document.getElementById(button.getAttribute("data-copy"));
      if (!source || !navigator.clipboard) { return; }
      navigator.clipboard.writeText(source.innerText).then(function () { button.textContent = "Copied"; });
    });
  });
})();
