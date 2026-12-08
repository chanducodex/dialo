// A shared clip that is still being cut: ask now and then whether it is ready, and reload when it is (or
// when cutting failed, or the link ended, so the page shows what is left). Busy or failing answers only
// slow the asking down: they never reload, so they never count as opens.
(function () {
  "use strict";
  var box = document.querySelector("[data-clip-status]");
  if (!box || !window.fetch) { return; }
  var url = box.getAttribute("data-clip-status"), waitMs = 4000, MAX_WAIT_MS = 60000, giveUpAt = Date.now() + 3600000;
  function later(ms) { if (Date.now() < giveUpAt) { window.setTimeout(check, ms); } }
  function slower() { waitMs = Math.min(MAX_WAIT_MS, waitMs * 2); later(waitMs); }
  function check() {
    fetch(url, { credentials: "same-origin", cache: "no-store" }).then(function (response) {
      if (response.status === 403 || response.status === 404) { window.location.reload(); return null; }
      if (!response.ok) { slower(); return null; }
      return response.json();
    }).then(function (data) {
      if (!data) { return; }
      if (data.state !== "preparing") { window.location.reload(); return; }
      later(waitMs);
    }).catch(slower);
  }
  later(3000);
})();
