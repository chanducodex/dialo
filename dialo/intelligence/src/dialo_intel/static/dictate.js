// Dialo by Atlas Systems: dictation in Chat. Records the microphone (up to 2 minutes), sends the recording
// to POST /chat/dictate, and puts the words in the question box for the person to check before sending.
// The browser asks for the microphone; nothing is recorded until the person presses Dictate (the mic button,
// whose label and pressed state say whether it is listening).
(function () {
  "use strict";
  var button = document.querySelector("[data-dictate]");
  var status = document.querySelector("[data-dictate-status]");
  var box = document.querySelector('form.chat-form textarea[name="question"]');
  function listening(on) {
    button.setAttribute("aria-pressed", on ? "true" : "false");
    button.setAttribute("aria-label", on ? "Stop dictating" : "Dictate");
    button.title = on ? "Stop dictating" : "Dictate (up to two minutes)";
  }
  if (!button || !box || !navigator.mediaDevices || !navigator.mediaDevices.getUserMedia || !window.MediaRecorder) { return; }
  var LIMIT_S = 120, recorder = null, stream = null, chunks = [], started = 0, timer = 0;
  var TYPES = ["audio/webm;codecs=opus", "audio/webm", "audio/ogg;codecs=opus", "audio/mp4"];
  button.hidden = false;

  function say(text) { if (status) { status.textContent = text; } }
  function sayBusy(text) {                 // the Dialo loader beside the words (static/loader.js)
    if (!status) { return; }
    status.textContent = "";
    if (window.DialoLoader) { status.appendChild(window.DialoLoader.node("sm", text, true)); } else { status.textContent = text; }
  }
  function clock(seconds) { var s = Math.max(0, Math.floor(seconds)); return Math.floor(s / 60) + ":" + ("0" + (s % 60)).slice(-2); }
  function chosenType() {
    for (var i = 0; i < TYPES.length; i += 1) { if (MediaRecorder.isTypeSupported(TYPES[i])) { return TYPES[i]; } }
    return "";
  }
  function release() {
    clearInterval(timer);
    if (stream) { stream.getTracks().forEach(function (track) { track.stop(); }); }
    stream = null; recorder = null;
    listening(false); button.disabled = false;
  }
  function insert(text) {
    var before = box.value.trim();
    box.value = before ? before + " " + text : text;
    box.dispatchEvent(new Event("input", { bubbles: true }));   // the box grows to fit and the draft is kept
    box.focus();
    box.setSelectionRange(box.value.length, box.value.length);
  }
  function send(blob) {
    button.disabled = true;
    sayBusy("Turning speech into text…");
    fetch("/chat/dictate", { method: "POST", credentials: "same-origin", body: blob,
                             headers: { "Content-Type": (blob.type || "audio/webm").split(";")[0] } })
      .then(function (r) {
        return r.json().catch(function () { return { error: "Dictation didn't work. Try again." }; })
          .then(function (data) { return { ok: r.ok, data: data }; });
      })
      .then(function (result) {
        if (result.ok && result.data.text) { insert(result.data.text); say("Check the text, then press Send."); }
        else { say(result.data.error || "Dictation didn't work. Try again."); }
      })
      .catch(function () { say("Dialo can't be reached. Try again."); })
      .then(function () { button.disabled = false; });
  }
  function start() {
    navigator.mediaDevices.getUserMedia({ audio: true }).then(function (granted) {
      stream = granted; chunks = [];
      var type = chosenType();
      recorder = type ? new MediaRecorder(stream, { mimeType: type }) : new MediaRecorder(stream);
      recorder.addEventListener("dataavailable", function (event) { if (event.data && event.data.size) { chunks.push(event.data); } });
      recorder.addEventListener("stop", function () {
        var blob = new Blob(chunks, { type: (recorder && recorder.mimeType) || type || "audio/webm" });
        release();
        if (blob.size) { send(blob); } else { say("Nothing was recorded. Check the microphone."); }
      });
      recorder.start(1000);
      started = Date.now();
      listening(true);
      say("Listening… 0:00 of 2:00");
      timer = setInterval(function () {
        var seconds = (Date.now() - started) / 1000;
        say("Listening… " + clock(seconds) + " of 2:00");
        if (seconds >= LIMIT_S) { stop(); }
      }, 500);
    }).catch(function (error) {
      release();
      say(error && error.name === "NotAllowedError"
        ? "Dialo can't use the microphone. Allow it in the browser's site settings."
        : "No microphone was found.");
    });
  }
  function stop() { if (recorder && recorder.state !== "inactive") { recorder.stop(); } }
  button.addEventListener("click", function () { if (recorder) { stop(); } else { start(); } });
})();
