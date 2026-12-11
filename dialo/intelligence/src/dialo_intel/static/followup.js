// The customer follow-up (templates/_followup_draft.html): "Open in email" and "Copy subject and body" follow what
// is in the subject and email boxes as you type, before the draft is saved. The mail link holds the customer
// recipients, the subject and the body (line breaks as CRLF); past MAX characters mail apps cut links, so the link
// hides and the page says to copy instead. Without this script both use the saved draft.
(function () {
  "use strict";
  var MAX = 2000;                   // followup_view.MAILTO_MAX

  function wire(box) {
    var subject = box.querySelector("[data-followup-subject]");
    var body = box.querySelector("[data-followup-body]");
    var link = box.querySelector("[data-followup-mailto]");
    var tooLong = box.querySelector("[data-followup-too-long]");
    var copy = box.querySelector("[data-followup-text]");
    if (!subject || !body) { return; }

    function update() {
      if (copy) { copy.textContent = "Subject: " + subject.value + "\n\n" + body.value; }
      if (!link) { return; }
      var href = "mailto:" + (link.getAttribute("data-to") || "") + "?subject=" + encodeURIComponent(subject.value) +
        "&body=" + encodeURIComponent(body.value.replace(/\r?\n/g, "\r\n"));
      var fits = href.length <= MAX;
      link.hidden = !fits;
      if (fits) { link.setAttribute("href", href); }
      if (tooLong) { tooLong.hidden = fits; }
    }

    subject.addEventListener("input", update);
    body.addEventListener("input", update);
  }

  Array.prototype.forEach.call(document.querySelectorAll("[data-followup]"), wire);
}());
