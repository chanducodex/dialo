/* The account page: Brief me and Done checkboxes work in place (no page jump), and the Ask buttons show they are
   waiting. Every control is a normal form first, so with this script off a click still posts and reloads. */
(function () {
  "use strict";

  var HEADERS = { "X-Requested-With": "fetch" };

  function post(form, body) {
    return fetch(form.getAttribute("action"), {
      method: "POST", headers: HEADERS, body: body, credentials: "same-origin"
    });
  }

  function say(box, text, extra) {
    box.textContent = "";
    var line = document.createElement("p");
    line.className = extra;
    line.textContent = text;
    box.appendChild(line);
  }

  // ---- Brief me: the brief appears under the header, the button waits ("Preparing…") ----
  function briefMe(form) {
    var button = form.querySelector("button");
    var box = document.getElementById("brief");
    var label = button.textContent;
    var working = false;
    form.addEventListener("submit", function (event) {
      event.preventDefault();
      if (working || !box) { return; }
      working = true;
      button.disabled = true;
      button.textContent = "Preparing…";
      button.setAttribute("aria-busy", "true");          // static/loader.js puts the Dialo loader beside the words
      box.setAttribute("aria-busy", "true");
      if (window.DialoLoader) {                          // and the brief's place shows it while it is written
        var wait = document.createElement("div");
        wait.className = "loading-panel";
        wait.appendChild(window.DialoLoader.node("lg", "Dialo is preparing the brief…", true));
        box.textContent = "";
        box.appendChild(wait);
      }
      post(form, new URLSearchParams()).then(function (response) {
        return response.text().then(function (text) { return { ok: response.ok, text: text }; });
      }).then(function (result) {
        if (result.ok) { box.innerHTML = result.text; } else { say(box, result.text, "acct-error"); }
      }, function () {
        say(box, "Couldn't reach Dialo. Check your connection and try again.", "acct-error");
      }).then(function () {
        working = false;
        button.disabled = false;
        button.removeAttribute("aria-busy");
        button.textContent = label;
        box.setAttribute("aria-busy", "false");
      });
    });
  }

  // ---- Done checkboxes: saved as you tick them; a failure puts the box back and says why ----
  function counts() {
    var rows = document.querySelectorAll("table.acct-actions tr.is-done").length;
    var all = document.querySelectorAll("table.acct-actions input[name=done]").length;
    var label = document.getElementById("actions-count");
    if (label) { label.textContent = (all - rows) + " open · " + rows + " done"; }
  }

  function doneBox(form) {
    var box = form.querySelector("input[type=checkbox]");
    var row = form.closest("tr");
    var error = document.getElementById("actions-error");
    box.addEventListener("change", function () {
      var wanted = box.checked;
      box.disabled = true;
      if (error) { error.hidden = true; }
      post(form, new URLSearchParams({ done: wanted ? "1" : "0" })).then(function (response) {
        if (!response.ok) { throw new Error("refused"); }
        row.classList.toggle("is-done", wanted);
        if (wanted) {
          row.classList.remove("is-overdue");
          var overdue = row.querySelector(".pill.bad");
          if (overdue) { overdue.remove(); }
          row.parentNode.appendChild(row);          // done items sit at the bottom, as they will after a reload
        }
        counts();
      }).catch(function () {
        box.checked = !wanted;
        if (error) {
          error.textContent = "Couldn't save that. Try again.";
          error.hidden = false;
        }
      }).then(function () { box.disabled = false; });
    });
  }

  // ---- Ask: the button says it is waiting, because an answer takes a few seconds ----
  function askForm(form) {
    form.addEventListener("submit", function (event) {
      var sent = event.submitter || form.querySelector("button");
      window.setTimeout(function () {     // after the browser has read the form
        document.querySelectorAll("form[data-ask] button").forEach(function (b) { b.disabled = true; });
        if (sent && !sent.classList.contains("chip")) { sent.textContent = "Asking…"; }
        if (sent) { sent.setAttribute("aria-busy", "true"); }     // the Dialo loader (static/loader.js)
      }, 0);
    });
  }

  document.querySelectorAll("form[data-brief]").forEach(briefMe);
  document.querySelectorAll("form[data-done]").forEach(doneBox);
  document.querySelectorAll("form[data-ask]").forEach(askForm);
  window.addEventListener("pageshow", function (event) {        // back button: a restored page must not stay waiting
    if (event.persisted) { window.location.reload(); }
  });
}());
