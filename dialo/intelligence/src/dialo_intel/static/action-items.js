// Action-item tick boxes (the meeting page, Home's promises, the digest): saved as you tick them, in place. Each is a
// normal form posting to /actions/<key>/done, so with this script off its Save button still posts and reloads.
// A ticked row is struck through; on Home (data-tick-hide) a ticked promise leaves the list. A failure puts the box
// back and says so under the list.
(function () {
  "use strict";
  if (!window.fetch || !window.FormData) { return; }

  function sayError(form, text) {
    var holder = form.closest("table, ul") || form.parentNode;
    var line = holder.nextElementSibling;
    if (!line || !line.hasAttribute("data-tick-error")) {
      line = document.createElement("p");
      line.className = "tick-error small";
      line.setAttribute("role", "alert");
      line.setAttribute("data-tick-error", "");
      holder.parentNode.insertBefore(line, holder.nextSibling);
    }
    line.textContent = text;
    line.hidden = !text;
  }

  function tick(form) {
    var box = form.querySelector("input[type=checkbox]");
    if (!box) { return; }
    var row = form.closest("tr, li");
    box.addEventListener("change", function () {
      var wanted = box.checked, data = new FormData(form);
      data.set("done", wanted ? "1" : "0");
      box.disabled = true;
      sayError(form, "");
      fetch(form.getAttribute("action"), {
        method: "POST", body: data, credentials: "same-origin", headers: { "X-Requested-With": "fetch" }
      }).then(function (response) {
        if (!response.ok) { throw new Error("refused"); }
        if (row) { row.classList.toggle("is-done", wanted); }
        if (row && wanted && form.hasAttribute("data-tick-hide")) { row.hidden = true; }
      }).catch(function () {
        box.checked = !wanted;
        sayError(form, "Couldn't save that. Try again.");
      }).then(function () { box.disabled = false; });
    });
  }

  Array.prototype.forEach.call(document.querySelectorAll("form[data-tick]"), tick);
}());
