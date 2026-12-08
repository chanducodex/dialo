// Dialo AI, Chat: the composer and the conversation. The question box grows with its text; Enter sends and
// Shift+Enter starts a new line (on a phone, Enter is a new line and the Send button sends). A question goes with
// fetch (Accept: application/json): your message and a "Dialo is thinking…" row show at once, and when the answer is
// saved the server says where to go and the page loads it. The newest message is brought into view, with a
// "Latest" button after scrolling up. A draft survives a reload, an attachment and a failed answer. Without this
// file the same forms post and redirect. Text is only ever set with textContent.
(function () {
  "use strict";
  var form = document.querySelector("form[data-chat-form]");
  var box = form && form.querySelector('textarea[name="question"]');
  if (!form || !box) { return; }
  var send = form.querySelector(".composer-send");
  var scroller = document.querySelector("[data-chat-scroll]");
  var thread = document.querySelector("[data-chat-thread]");
  var jump = document.querySelector("[data-jump-latest]");
  var problem = document.querySelector("[data-chat-error]");
  var pending = document.getElementById("chat-pending");
  var phone = window.matchMedia && window.matchMedia("(hover: none) and (pointer: coarse)").matches;
  var DRAFT = "dialo-chat-draft:" + location.pathname, CARRY = "dialo-chat-carry";
  var GROW_LIMIT = 0.4, SHOW_SECONDS_AFTER = 3, NOTE_AFTER = 20, NEAR_BOTTOM = 80;
  var busy = false, timer = 0;

  function store(key, value) {
    try { if (value) { sessionStorage.setItem(key, value); } else { sessionStorage.removeItem(key); } } catch (e) { /* private mode */ }
  }
  function stored(key) { try { return sessionStorage.getItem(key) || ""; } catch (e) { return ""; } }

  // ---- the box grows with its text ----------------------------------------------------------------------------
  function grow() {
    box.style.height = "auto";
    var limit = Math.round(window.innerHeight * GROW_LIMIT);
    box.style.height = Math.min(box.scrollHeight + 2, limit) + "px";
    box.style.overflowY = box.scrollHeight > limit ? "auto" : "hidden";
  }

  // ---- drafts: kept while typing; carried across an attachment or a failed answer --------------------------------
  function carry(text, sent) { store(CARRY, text ? JSON.stringify({ text: text, sent: sent }) : ""); }
  function restore() {
    var carried = null;
    try { carried = JSON.parse(stored(CARRY) || "null"); } catch (e) { carried = null; }
    store(CARRY, "");
    var failed = Boolean(document.querySelector("main .banner.err"));
    if (box.value) { return; }
    if (carried && carried.text && (!carried.sent || failed)) { box.value = carried.text; }
    else if (stored(DRAFT)) { box.value = stored(DRAFT); }
  }

  // ---- scrolling: the newest message in view, and "Latest" after scrolling up ------------------------------------
  function nearBottom() { return !scroller || scroller.scrollHeight - scroller.scrollTop - scroller.clientHeight < NEAR_BOTTOM; }
  function toBottom(smooth) { if (scroller) { scroller.scrollTo({ top: scroller.scrollHeight, behavior: smooth ? "smooth" : "auto" }); } }
  function showNewest() {
    var messages = thread ? thread.querySelectorAll(".msg") : [];
    if (!scroller || !messages.length) { return; }
    var last = messages[messages.length - 1], asked = last.previousElementSibling;
    var start = asked && asked.classList.contains("user") ? asked : last;
    var top = start.getBoundingClientRect().top - scroller.getBoundingClientRect().top + scroller.scrollTop - 16;
    // the newest question and its answer fit: show the end; else show the question, so the answer reads from its start
    if (scroller.scrollHeight - top <= scroller.clientHeight) { toBottom(false); } else { scroller.scrollTop = top; }
  }
  function syncJump() { if (jump) { jump.hidden = nearBottom(); } }

  // ---- sending -------------------------------------------------------------------------------------------------
  function setBusy(on) {
    busy = on;
    form.classList.toggle("busy", on);
    box.readOnly = on;
    if (send) { send.disabled = on; }
    Array.prototype.forEach.call(form.querySelectorAll("[data-attach-pick], [data-dictate]"), function (b) { b.disabled = on; });
  }
  function say(text) {
    if (!problem) { return; }
    problem.textContent = text;
    problem.hidden = !text;
  }
  function showPending(text) {
    var empty = document.querySelector("[data-chat-empty]");
    if (empty) { empty.hidden = true; }
    var copy = pending.content.cloneNode(true);
    copy.querySelector("[data-pending-text]").textContent = text;
    var clock = copy.querySelector("[data-thinking-time]"), note = copy.querySelector("[data-thinking-note]");
    var nodes = Array.prototype.slice.call(copy.children);
    thread.appendChild(copy);
    var started = Date.now();
    timer = window.setInterval(function () {
      var seconds = Math.floor((Date.now() - started) / 1000);
      if (clock && seconds >= SHOW_SECONDS_AFTER) { clock.textContent = seconds + " s"; }
      if (note && seconds >= NOTE_AFTER) { note.hidden = false; }
    }, 1000);
    toBottom(true);
    return nodes;
  }
  function go(where) {
    var target = new URL(where, location.href);
    if (target.pathname === location.pathname && target.search === location.search) { location.reload(); }
    else { location.assign(target.href); }
  }
  function ask(text) {
    var data = new FormData(form);              // read before anything is disabled
    data.set("question", text);
    carry(text, true);
    store(DRAFT, "");
    say("");
    var shown = showPending(text);
    box.value = "";
    grow();
    setBusy(true);
    fetch(form.action, { method: "POST", body: data, credentials: "same-origin", headers: { "Accept": "application/json" } })
      .then(function (response) {
        if ((response.headers.get("content-type") || "").indexOf("application/json") !== -1) {
          return response.json().then(function (answer) { return answer.location; });
        }
        return response.ok ? response.url : "";   // a server without the JSON answer sends the page itself
      })
      .then(function (where) {
        if (!where) { throw new Error("no answer"); }
        go(where);
      })
      .catch(function () {
        window.clearInterval(timer);
        shown.forEach(function (node) { if (node.parentNode) { node.parentNode.removeChild(node); } });
        setBusy(false);
        box.value = text;
        grow();
        say("Dialo can't be reached right now. Your question is still in the box: press Send to try again.");
        box.focus();
      });
  }

  form.addEventListener("submit", function (event) {
    if (!window.fetch || !window.FormData || !pending || !thread) { return; }   // the plain form post
    event.preventDefault();
    var text = box.value.trim();
    if (!busy && text) { ask(text); }
  });
  box.addEventListener("keydown", function (event) {
    if (event.key !== "Enter" || event.shiftKey || event.altKey || event.isComposing || event.keyCode === 229) { return; }
    if (event.defaultPrevented || phone) { return; }      // the "/" skill menu took it, or a phone's Enter: a new line
    event.preventDefault();
    if (busy) { return; }
    if (typeof form.requestSubmit === "function") { form.requestSubmit(); } else if (box.value.trim()) { form.submit(); }
  });
  box.addEventListener("input", function () { grow(); store(DRAFT, box.value); });

  // ---- the suggestions on a new chat go the same way ---------------------------------------------------------------
  var suggestions = document.querySelector("form[data-chat-suggestions]");
  if (suggestions) {
    suggestions.addEventListener("submit", function (event) {
      var chosen = event.submitter && event.submitter.value;
      if (!chosen || !window.fetch || !pending || !thread) { return; }
      event.preventDefault();
      if (!busy) { ask(chosen); }
    });
  }

  // ---- "+" attaches a file: the Context panel's form, sent as soon as one is picked ----------------------------------
  var pick = form.querySelector("[data-attach-pick]"), upload = document.getElementById("chat-upload");
  if (pick && upload && upload.form) {
    var picking = false;
    pick.hidden = false;
    pick.addEventListener("click", function () { picking = true; upload.click(); });
    upload.addEventListener("change", function () {
      if (!picking || !upload.files.length) { return; }
      picking = false;
      say("");
      if (typeof upload.form.requestSubmit === "function") { upload.form.requestSubmit(); } else { upload.form.submit(); }
    });
    upload.form.addEventListener("submit", function () { carry(box.value.trim(), false); });
  }

  // ---- copy an answer -------------------------------------------------------------------------------------------------
  Array.prototype.forEach.call(document.querySelectorAll("[data-chat-copy]"), function (button) {
    var source = document.getElementById(button.getAttribute("data-chat-copy")), label = button.querySelector("span");
    if (!source || !navigator.clipboard) { return; }
    button.hidden = false;
    button.addEventListener("click", function () {
      navigator.clipboard.writeText(source.innerText).then(function () {
        if (label) { label.textContent = "Copied"; window.setTimeout(function () { label.textContent = "Copy"; }, 2000); }
      });
    });
  });

  if (scroller) { scroller.addEventListener("scroll", syncJump, { passive: true }); }
  if (jump) { jump.addEventListener("click", function () { toBottom(true); }); }
  // Back to a page that was waiting for an answer: load it afresh instead of showing a stale "thinking" row
  window.addEventListener("pageshow", function (event) { if (event.persisted && busy) { location.reload(); } });

  restore();
  grow();
  showNewest();
  window.requestAnimationFrame(function () { showNewest(); syncJump(); });
  if (!phone) { box.focus({ preventScroll: true }); }     // a phone would open its keyboard over the answer
})();
