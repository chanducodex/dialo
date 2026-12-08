// Planning a meeting: the date and time are the browser's local time. Send the browser's UTC offset so the
// server stores the right moment, and show a saved plan's time in local time. Without this file the server
// uses its own time zone.
(function () {
  "use strict";
  var form = document.querySelector("form[data-plan]");
  if (!form) { return; }
  var when = form.querySelector('input[name="when"]'), offset = form.querySelector('input[name="tz_offset"]');
  var pad = function (n) { return String(n).padStart(2, "0"); };
  var saved = when && when.getAttribute("data-utc");
  if (saved) {
    var d = new Date(saved);
    if (!isNaN(d.getTime())) {
      when.value = d.getFullYear() + "-" + pad(d.getMonth() + 1) + "-" + pad(d.getDate()) + "T" + pad(d.getHours()) + ":" + pad(d.getMinutes());
    }
  }
  function setOffset() {
    var picked = when && when.value ? new Date(when.value) : new Date();
    if (offset) { offset.value = String(isNaN(picked.getTime()) ? new Date().getTimezoneOffset() : picked.getTimezoneOffset()); }
  }
  form.addEventListener("submit", setOffset);
  setOffset();
})();
