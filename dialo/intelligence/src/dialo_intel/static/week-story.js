// "This week: what changed" is on the page at once, with the templated sentences. When Dialo has no written story yet,
// this asks for it and puts the finished card where the first one was: no reload, and the reader's place is kept.
(function () {
  "use strict";
  var card = document.querySelector("[data-week-story][data-pending]");
  if (!card || !window.fetch || !window.DOMParser) { return; }
  var status = card.querySelector("[data-week-story-status]");
  if (status) { status.hidden = false; }          // a plain waiting line: Claude takes about half a minute

  fetch(card.getAttribute("data-src"), {
    credentials: "same-origin", cache: "no-store", headers: { "X-Requested-With": "fetch", Accept: "text/html" }
  }).then(function (response) {
    if (!response.ok) { throw new Error("HTTP " + response.status); }
    return response.text();
  }).then(function (html) {
    var fresh = new DOMParser().parseFromString(html, "text/html").querySelector("[data-week-story]");
    if (!fresh || !card.parentNode) { throw new Error("no card"); }
    card.parentNode.replaceChild(document.importNode(fresh, true), card);          // Dialo's own card, escaped by the server
  }).catch(function () {
    if (status) { status.hidden = true; }          // the templated sentences above stay
  });
}());
