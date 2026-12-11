// The transcript in real time while the notetaker is in the meeting. Dialo relays each line as the engine transcribes
// it (server-sent events from /meetings/{id}/live/stream): drafts show in grey and are replaced when confirmed, and
// withdrawn drafts disappear. Lines already on the page are recognised by speaker and start time, so nothing shows
// twice. Everything is written with textContent. If the stream can't be used, the page's regular updates take over.
(function () {
  "use strict";
  var marker = document.querySelector("[data-live-stream]");
  var list = document.querySelector('[data-live-region="segments"]');
  if (!marker || !list || !window.EventSource) { return; }
  var base = marker.getAttribute("data-live-stream");
  if (!/^\/meetings\/\d+\/live\/stream$/.test(base)) { return; }
  var counter = document.querySelector('[data-live-region="count-transcript"]');
  var speakerSelect = document.getElementById("transcript-speaker");
  var GAP_MS = 60000, DRAFT_TTL_MS = 30000, COLOURS = 8, MAX_ERRORS = 6;
  // lines: confirmed lines shown by this stream, by segment id. The engine can confirm a line again with better
  // text (hosted transcription revises a line as more audio arrives): the newest text replaces what is shown.
  var seen = {}, drafts = {}, lines = {}, colours = {}, source = null, errors = 0, sweeper = null, jump = null;
  var pinned = true;              // showing the newest lines, until the person scrolls up to read

  function key(speaker, startMs) { return speaker + "|" + startMs; }

  function index() {
    Array.prototype.forEach.call(list.querySelectorAll(".seg[data-speaker]"), function (seg) {
      var speaker = seg.getAttribute("data-speaker");
      if (!Object.prototype.hasOwnProperty.call(colours, speaker)) {
        colours[speaker] = parseInt(seg.getAttribute("data-colour"), 10) || 0;
      }
      (seg.getAttribute("data-starts") || "").split(" ").forEach(function (ms) { if (ms) { seen[key(speaker, ms)] = true; } });
    });
  }

  function colourOf(speaker) {
    if (!Object.prototype.hasOwnProperty.call(colours, speaker)) { colours[speaker] = Object.keys(colours).length % COLOURS; }
    return colours[speaker];
  }

  function clock(ms) {
    var whole = Math.max(0, Math.floor(ms / 1000)), hours = Math.floor(whole / 3600), rest = whole % 3600;
    var mm = String(Math.floor(rest / 60)).padStart(2, "0"), ss = String(rest % 60).padStart(2, "0");
    return hours ? hours + ":" + mm + ":" + ss : mm + ":" + ss;
  }

  function lastOf(seg) {
    var starts = (seg.getAttribute("data-starts") || "").split(" ").filter(Boolean);
    return starts.length ? parseInt(starts[starts.length - 1], 10) : parseInt(seg.getAttribute("data-draft-ms") || "0", 10);
  }

  function newBlock(s) {
    var empty = list.querySelector(":scope > p.muted");
    if (empty && !list.querySelector(".seg")) { empty.parentNode.removeChild(empty); }
    var seg = document.createElement("div");
    seg.className = "seg live-new";
    seg.setAttribute("data-speaker", s.speaker);
    seg.setAttribute("data-colour", String(colourOf(s.speaker)));
    seg.setAttribute("data-starts", "");
    seg.setAttribute("data-text", s.speaker.toLowerCase());
    var when = document.createElement("div"), label = document.createElement("span");
    label.className = "muted small";
    label.textContent = clock(s.start_ms);
    when.appendChild(label);
    var body = document.createElement("div"), who = document.createElement("div");
    who.className = "who spk" + colourOf(s.speaker);
    who.textContent = s.speaker;
    body.appendChild(who);
    seg.appendChild(when);
    seg.appendChild(body);
    list.appendChild(seg);
    addSpeakerOption(s.speaker);
    return seg;
  }

  function addSpeakerOption(speaker) {
    if (!speakerSelect) { return; }
    var exists = Array.prototype.some.call(speakerSelect.options, function (o) { return o.value === speaker; });
    if (!exists) { var option = document.createElement("option"); option.value = speaker; option.textContent = speaker; speakerSelect.appendChild(option); }
  }

  function blockFor(s) {
    var blocks = list.querySelectorAll(".seg");
    var last = blocks.length ? blocks[blocks.length - 1] : null;
    if (last && last.getAttribute("data-speaker") === s.speaker && s.start_ms - lastOf(last) <= GAP_MS) { return last; }
    return newBlock(s);
  }

  function dropDraft(id) {
    var draft = drafts[id];
    if (!draft) { return; }
    delete drafts[id];
    var seg = draft.el.closest(".seg");
    if (draft.el.parentNode) { draft.el.parentNode.removeChild(draft.el); }
    if (seg && seg.parentNode && !seg.querySelector("p")) { seg.parentNode.removeChild(seg); }
  }

  // Start again from what the page shows: after a reconnect, or after the page swapped the transcript in place.
  function reset() {
    Object.keys(drafts).forEach(dropDraft);
    seen = {};
    lines = {};
    index();
  }

  // A confirmed line came again with different text: show the new text, and keep the block's search text in step.
  function revise(line, text) {
    if (!line.el.isConnected || line.el.textContent === text) { return; }
    line.el.textContent = text;
    var parts = [(line.seg.getAttribute("data-speaker") || "").toLowerCase()];
    Array.prototype.forEach.call(line.seg.querySelectorAll("p"), function (p) { parts.push(p.textContent.toLowerCase()); });
    line.seg.setAttribute("data-text", parts.join(" ").trim());
  }

  // Where the page's transcript got to: the stream sends anything confirmed after it (and the browser hands back
  // the last event id on reconnect), so lines confirmed while connecting are never lost.
  function streamUrl() {
    var latest = 0;
    Array.prototype.forEach.call(list.querySelectorAll(".seg[data-starts]"), function (seg) {
      (seg.getAttribute("data-starts") || "").split(" ").forEach(function (ms) {
        var n = parseInt(ms, 10);
        if (n > latest) { latest = n; }
      });
    });
    return base + "?after=" + latest;
  }

  function add(s) {
    if (s.completed) {
      dropDraft(s.id);
      Object.keys(drafts).forEach(function (id) {             // that speaker's older drafts are settled now
        if (drafts[id].speaker === s.speaker && drafts[id].start <= s.start_ms) { dropDraft(id); }
      });
      if (s.id && Object.prototype.hasOwnProperty.call(lines, s.id)) { revise(lines[s.id], s.text); return false; }
      var k = key(s.speaker, s.start_ms);
      if (seen[k]) { return false; }
      seen[k] = true;
      var seg = blockFor(s), p = document.createElement("p");
      p.textContent = s.text;
      seg.lastChild.appendChild(p);
      if (s.id) { lines[s.id] = { el: p, seg: seg }; }
      seg.setAttribute("data-starts", ((seg.getAttribute("data-starts") || "") + " " + s.start_ms).trim());
      seg.setAttribute("data-text", (seg.getAttribute("data-text") + " " + s.text.toLowerCase()).trim());
      return true;
    }
    if (seen[key(s.speaker, s.start_ms)]) { return false; }       // already confirmed
    var draft = drafts[s.id];
    if (draft) { draft.el.textContent = s.text; draft.at = Date.now(); return false; }
    var block = blockFor(s), line = document.createElement("p");
    line.className = "draft";
    line.textContent = s.text;
    block.lastChild.appendChild(line);
    if (!block.getAttribute("data-starts")) { block.setAttribute("data-draft-ms", String(s.start_ms)); }
    drafts[s.id] = { el: line, at: Date.now(), speaker: s.speaker, start: s.start_ms };
    return false;
  }

  // On the meeting page the transcript scrolls in its own box; without one the page itself scrolls.
  function boxed() {
    var overflow = window.getComputedStyle(list).overflowY;
    return overflow === "auto" || overflow === "scroll";
  }

  function nearBottom() {
    if (boxed()) { return list.scrollHeight - list.scrollTop - list.clientHeight < 80; }
    return window.innerHeight + window.scrollY >= document.documentElement.scrollHeight - 160;
  }

  function toLatest() {
    if (boxed()) { list.scrollTop = list.scrollHeight; } else { window.scrollTo(0, document.documentElement.scrollHeight); }
    if (jump) { jump.hidden = true; }
  }

  // Someone reading further up keeps their place: new lines show a button that brings them to the newest. The
  // button hides once used, so focus moves to the transcript rather than being lost.
  function offerLatest() {
    if (!jump) {
      jump = document.createElement("button");
      jump.type = "button";
      jump.className = "btn small new-lines";
      jump.appendChild(document.createTextNode("New lines "));
      var arrow = document.createElement("span");
      arrow.setAttribute("aria-hidden", "true");
      arrow.textContent = "↓";
      jump.appendChild(arrow);
      jump.addEventListener("click", function () {
        if (boxed()) { list.focus({ preventScroll: true }); }
        toLatest();
      });
      list.parentNode.insertBefore(jump, list.nextSibling);
    }
    jump.hidden = false;
  }

  // Only the person scrolling the transcript itself (its box, or the page when it has no box) moves them off the
  // newest lines: the page scrolling around a boxed transcript leaves it following.
  function settle(event) {
    if ((event.currentTarget === list) !== boxed()) { return; }
    pinned = nearBottom();
    if (jump && pinned) { jump.hidden = true; }
  }

  function changed(added) {
    if (added && counter) {
      var now = parseInt(counter.textContent, 10) || 0;
      counter.textContent = String(now + added);
    }
    document.dispatchEvent(new CustomEvent("dialo:live-updated", { detail: { regions: ["segments"] } }));
  }

  function read(event) {
    try { return JSON.parse(event.data); } catch (e) { return null; }
  }

  function close() {
    if (source) { source.close(); source = null; }
    if (sweeper) { clearInterval(sweeper); sweeper = null; }
    document.body.removeAttribute("data-live-stream");
  }

  function open() {
    index();
    source = new EventSource(streamUrl());
    source.addEventListener("ready", function () {
      errors = 0;
      reset();                                    // a reconnect: drafts from before may never be confirmed
      document.body.setAttribute("data-live-stream", "on");
    });
    source.addEventListener("segments", function (event) {
      var data = read(event);
      if (!data || !Array.isArray(data.segments)) { return; }
      var panel = list.closest("[data-panel]");
      var follow = pinned && !(panel && panel.hidden), added = 0, before = list.scrollHeight;
      data.segments.forEach(function (s) {
        if (s && typeof s.text === "string" && typeof s.speaker === "string" && typeof s.start_ms === "number") {
          if (add(s)) { added += 1; }
        }
      });
      changed(added);
      if (follow) { toLatest(); } else if (list.scrollHeight > before && !(panel && panel.hidden)) { offerLatest(); }
    });
    source.addEventListener("retract", function (event) {
      var data = read(event);
      if (data && Array.isArray(data.ids)) { data.ids.forEach(dropDraft); changed(0); }
    });
    source.addEventListener("cue", function (event) {         // a tracked topic came up: cue-cards.js shows its card
      var data = read(event);
      if (data) { document.dispatchEvent(new CustomEvent("dialo:live-cue", { detail: data })); }
    });
    source.addEventListener("status", function (event) {
      var data = read(event);
      if (!data) { return; }
      document.dispatchEvent(new CustomEvent("dialo:live-status", { detail: data }));
      if (data.ended) { close(); }
    });
    source.addEventListener("unavailable", close);       // the regular updates take over
    source.addEventListener("busy", close);
    source.onerror = function () {
      document.body.removeAttribute("data-live-stream");
      errors += 1;
      if (errors >= MAX_ERRORS || (source && source.readyState === EventSource.CLOSED)) { close(); }
    };
  }

  sweeper = setInterval(function () {                    // a draft nobody confirmed for a while is dropped
    var now = Date.now();
    Object.keys(drafts).forEach(function (id) { if (now - drafts[id].at > DRAFT_TTL_MS) { dropDraft(id); } });
  }, 5000);
  // The page's regular updates replaced the transcript (while the stream was down): read it again
  document.addEventListener("dialo:live-updated", function (event) {
    var detail = event.detail || {};
    if (detail.source === "poll" && (detail.regions || []).indexOf("segments") !== -1) { drafts = {}; seen = {}; index(); }
  });
  document.addEventListener("dialo:live-stopped", close);   // signed out, or the page stopped updating
  window.addEventListener("pagehide", close);
  list.addEventListener("scroll", settle, { passive: true });
  if (!boxed()) { window.addEventListener("scroll", settle, { passive: true }); }
  open();
})();
