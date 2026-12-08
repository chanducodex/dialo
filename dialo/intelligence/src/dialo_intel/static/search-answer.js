/* Transcript search: "Answer from these N moments" works in place. The form is a normal form first (with this script
   off, it posts and the page comes back with the answer in it); here it asks for the answer alone and shows it under
   the button, with a visible waiting state. No inline script: this file is the only script the page adds. */
(function () {
  "use strict";

  var form = document.getElementById("search-answer-form");
  var box = document.getElementById("search-answer");
  var wait = document.getElementById("search-answer-wait");
  var button = form && form.querySelector("button[type=submit]");
  if (!form || !box || !button) { return; }

  var label = button.textContent;
  var working = false;

  function say(text, className) {
    box.textContent = "";
    var line = document.createElement("p");
    line.className = className;
    line.textContent = text;                         // plain text: a reply is never markup here
    box.appendChild(line);
  }

  function waiting(on) {
    working = on;
    button.disabled = on;
    if (on) { button.setAttribute("aria-busy", "true"); } else { button.removeAttribute("aria-busy"); }
    box.setAttribute("aria-busy", on ? "true" : "false");
    if (wait) { wait.hidden = !on; }
  }

  form.addEventListener("submit", function (event) {
    event.preventDefault();
    if (working) { return; }
    waiting(true);
    box.textContent = "";
    fetch(form.getAttribute("action"), {
      method: "POST", credentials: "same-origin",
      headers: { "X-Requested-With": "fetch" },
      body: new URLSearchParams(new FormData(form))
    }).then(function (response) {
      return response.text().then(function (text) { return { ok: response.ok, text: text }; });
    }).then(function (result) {
      if (result.ok) { box.innerHTML = result.text; } else { say(result.text, "banner err"); }   // the server's fragment: escaped there
    }, function () {
      say("Couldn't reach Dialo. Check your connection and try again.", "banner err");
    }).then(function () {
      waiting(false);
      button.textContent = label;
    });
  });

  // Back to this page from the browser's cache: nothing is waiting any more
  window.addEventListener("pageshow", function (event) { if (event.persisted) { waiting(false); } });
})();
