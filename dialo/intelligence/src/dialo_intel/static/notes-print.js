// The print page for a meeting's notes (templates/notes_print.html): its button opens the browser's print dialog,
// where the notes can also be saved as PDF.
(function () {
  "use strict";
  Array.prototype.forEach.call(document.querySelectorAll("[data-print]"), function (button) {
    button.addEventListener("click", function () { window.print(); });
  });
}());
