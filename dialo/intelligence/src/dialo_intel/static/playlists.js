// Add to playlist on a meeting page: "Now" copies the recording's current position into the From or To box.
(function () {
  "use strict";
  var player = document.getElementById("player");
  Array.prototype.forEach.call(document.querySelectorAll("[data-playlist-mark]"), function (button) {
    button.addEventListener("click", function () {
      var form = button.closest("form");
      var input = form && form.querySelector('[data-playlist-at="' + button.getAttribute("data-playlist-mark") + '"]');
      if (player && input) { input.value = (Math.round((player.currentTime || 0) * 10) / 10).toFixed(1); }
    });
  });
})();
