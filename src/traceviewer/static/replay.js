/* Session replay player: snapshots drawn in a sandboxed frame (scaled to fit, scrolled by moving the frame), a cursor
   and click ripples on top, a seek bar, speed and skip-inactivity. */
(function () {
  var view = document.getElementById("rp-view"); if (!view) return;
  var base = view.getAttribute("data-src"), tq = view.getAttribute("data-tq") || "";
  var frame = document.getElementById("rp-frame"), stage = document.getElementById("rp-stage"), cursor = document.getElementById("rp-cursor"), msg = document.getElementById("rp-msg");
  var play = document.getElementById("rp-play"), seek = document.getElementById("rp-seek"), tlabel = document.getElementById("rp-time"), speed = document.getElementById("rp-speed"), skip = document.getElementById("rp-skip"), list = document.getElementById("rp-list");
  var events = [], dur = +seek.max || 0, now = 0, playing = false, last = 0, shownSnap = -1, vw = 1280, vh = 800, dh = 800;
  function fmt(ms) { var s = Math.floor(ms / 1000); return Math.floor(s / 60) + ":" + ("0" + (s % 60)).slice(-2); }
  function fit() {
    var scale = Math.min(view.clientWidth / vw, 1);
    frame.style.width = vw + "px"; frame.style.height = Math.max(dh, vh) + "px";
    stage.style.width = vw + "px"; stage.style.height = vh + "px"; stage.style.transform = "scale(" + scale + ")";
    view.style.height = Math.round(vh * scale) + "px";
  }
  function state(t) {  // the snapshot, scroll and pointer in effect at time t
    var s = { snap: null, x: 0, y: 0, sx: 0, sy: 0, w: null, h: null };
    for (var i = 0; i < events.length && events[i].t <= t; i++) {
      var e = events[i];
      if (e.k === "snap") { s.snap = e; s.w = e.w; s.h = e.h; }
      else if (e.k === "move" || e.k === "click") { s.x = e.x; s.y = e.y; }
      else if (e.k === "scroll") { s.sx = e.x; s.sy = e.y; }
      else if (e.k === "resize") { s.w = e.w; s.h = e.h; }
    }
    return s;
  }
  function render(t) {
    var s = state(t);
    if (!s.snap) { msg.hidden = false; msg.textContent = "No snapshot yet at this point."; return; }
    msg.hidden = true;
    vw = s.w || vw; vh = s.h || vh; dh = s.snap.dh || vh;
    if (s.snap.i !== shownSnap) { shownSnap = s.snap.i; frame.src = base + "/frame/" + s.snap.i + tq; }
    fit();
    frame.style.transform = "translate(" + (-s.sx) + "px," + (-s.sy) + "px)";
    cursor.style.transform = "translate(" + s.x + "px," + s.y + "px)";
    seek.value = t; tlabel.textContent = fmt(t) + " / " + fmt(dur);
  }
  function ripple(e) {
    var r = document.createElement("i"); r.className = "rpclick"; r.style.left = e.x + "px"; r.style.top = e.y + "px";
    stage.appendChild(r); setTimeout(function () { r.remove(); }, 700);
  }
  function tick(ts) {
    if (!playing) return;
    var dt = (ts - last) * (+speed.value || 1); last = ts;
    var prev = now; now = Math.min(dur, now + dt);
    if (skip.checked) {  // jump over gaps of more than 3 s with nothing happening
      var next = events.find(function (e) { return e.t > prev; });
      if (next && next.t - prev > 3000 && now < next.t) now = next.t - 200;
    }
    events.forEach(function (e) { if (e.k === "click" && e.t > prev && e.t <= now) ripple(e); });
    render(now);
    if (now >= dur) { setPlaying(false); return; }
    requestAnimationFrame(tick);
  }
  function setPlaying(on) {
    playing = on; play.setAttribute("aria-label", on ? "Pause" : "Play");
    play.firstElementChild.innerHTML = on ? '<path d="M5 3.5v9M11 3.5v9"/>' : '<path d="M5 3.5v9l7-4.5z"/>';
    if (on) { if (now >= dur) now = 0; last = performance.now(); requestAnimationFrame(tick); }
  }
  play.addEventListener("click", function () { setPlaying(!playing); });
  seek.addEventListener("input", function () { now = +seek.value; render(now); });
  addEventListener("resize", fit);
  fetch(base + "/events.json" + tq, { credentials: "same-origin" }).then(function (r) { return r.json(); }).then(function (j) {
    events = j.events || []; dur = Math.max(dur, events.length ? events[events.length - 1].t : 0); seek.max = dur;
    var prevUrl = null;
    events.forEach(function (e) {
      if (e.k === "move" || e.k === "scroll" || e.k === "resize") return;
      var label = e.k === "snap" ? (e.url !== prevUrl ? "Page " + (e.url || "") : "Page changed") : null;
      if (e.k === "snap") prevUrl = e.url;
      var li = document.createElement("li"), b = document.createElement("button");
      b.type = "button"; b.className = "linkbtn rpev " + e.k;
      b.textContent = fmt(e.t) + "  " + (label ? label : e.k === "click" ? "Click" : e.k === "nav" ? "Navigate " + (e.url || "") : "Error: " + (e.message || ""));
      b.addEventListener("click", function () { now = e.t; render(now); });
      li.appendChild(b); list.appendChild(li);
    });
    render(0);
  }).catch(function () { msg.hidden = false; msg.textContent = "The recording could not be loaded."; });
})();
