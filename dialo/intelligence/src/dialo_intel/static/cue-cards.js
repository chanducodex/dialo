// Cue cards on the rep's live call page. The transcript stream (live-transcript.js) passes on each `cue` event as a
// "dialo:live-cue" DOM event; this shows the tracker's card (talking points, proof points, links to Dialo pages) at the
// top of the panel, with a button to dismiss it, and adds it to the list of cards shown in this call. A card already
// on screen for the same tracker is replaced, never stacked. Everything is written with textContent, and a link is
// kept only when it is a path on Dialo itself.
(function () {
  "use strict";
  var panel = document.querySelector("[data-cue-cards]");
  if (!panel) { return; }
  var list = panel.querySelector("[data-cue-list]"), log = panel.querySelector("[data-cue-log]");
  var empty = panel.querySelector("[data-cue-empty]"), count = panel.querySelector("[data-cue-count]");
  var MAX_SHOWN = 3, onScreen = {};

  function clock(ms) {
    var whole = Math.max(0, Math.floor(ms / 1000)), hours = Math.floor(whole / 3600), rest = whole % 3600;
    var mm = String(Math.floor(rest / 60)).padStart(2, "0"), ss = String(rest % 60).padStart(2, "0");
    return hours ? hours + ":" + mm + ":" + ss : mm + ":" + ss;
  }

  function dialoPath(href) {
    return typeof href === "string" && /^\/(?![\/\\])\S*$/.test(href) ? href : null;
  }

  function el(tag, className, text) {
    var node = document.createElement(tag);
    if (className) { node.className = className; }
    if (text) { node.textContent = text; }
    return node;
  }

  function points(title, values) {
    var good = (Array.isArray(values) ? values : []).filter(function (v) { return typeof v === "string" && v; });
    if (!good.length) { return null; }
    var box = el("div", "cue-points");
    box.appendChild(el("div", "cue-points-title", title));
    var ul = el("ul");
    good.forEach(function (v) { ul.appendChild(el("li", "", v)); });
    box.appendChild(ul);
    return box;
  }

  function links(values) {
    var row = el("p", "cue-links small");
    (Array.isArray(values) ? values : []).forEach(function (link) {
      var href = link && dialoPath(link.href);
      if (!href) { return; }
      var a = el("a", "", typeof link.label === "string" && link.label ? link.label : href);
      a.href = href;
      a.target = "_blank";
      a.rel = "noopener";
      row.appendChild(a);
    });
    return row.childNodes.length ? row : null;
  }

  function dismiss(card, id) {
    if (card.parentNode) { card.parentNode.removeChild(card); }
    if (onScreen[id] === card) { delete onScreen[id]; }
    if (empty) { empty.hidden = list.children.length > 0; }
  }

  function card(cue) {
    var box = el("article", "cue-card");
    var head = el("div", "cue-head");
    head.appendChild(el("strong", "", cue.name));
    head.appendChild(el("span", "pill", cue.category || ""));
    var close = el("button", "linkbtn small cue-dismiss", "Dismiss");
    close.type = "button";
    close.addEventListener("click", function () { dismiss(box, cue.tracker); });
    head.appendChild(close);
    box.appendChild(head);
    var said = (cue.speaker ? cue.speaker + " at " : "At ") + clock(cue.at_ms) + ": “" + (cue.quote || cue.phrase || "") + "”";
    box.appendChild(el("p", "muted small cue-said", said));
    [points("Talking points", cue.points), points("Proof points", cue.proof), links(cue.links)].forEach(function (part) {
      if (part) { box.appendChild(part); }
    });
    return box;
  }

  function remember(cue) {
    if (log) {
      var item = el("li", "", cue.name + " ");
      item.appendChild(el("span", "muted", "at " + clock(cue.at_ms)));
      log.appendChild(item);
    }
    if (count) { count.textContent = String((parseInt(count.textContent, 10) || 0) + 1); }
  }

  document.addEventListener("dialo:live-cue", function (event) {
    var cue = event.detail || {};
    if (typeof cue.name !== "string" || typeof cue.at_ms !== "number") { return; }
    if (onScreen[cue.tracker]) { dismiss(onScreen[cue.tracker], cue.tracker); }
    var box = card(cue);
    onScreen[cue.tracker] = box;
    list.insertBefore(box, list.firstChild);
    while (list.children.length > MAX_SHOWN) {           // the oldest card makes room
      var oldest = list.lastChild;
      Object.keys(onScreen).forEach(function (id) { if (onScreen[id] === oldest) { delete onScreen[id]; } });
      list.removeChild(oldest);
    }
    if (empty) { empty.hidden = true; }
    remember(cue);
  });
})();
