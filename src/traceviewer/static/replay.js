/* Session replay player. New recordings ("full" node tree + "m"/"in" changes, like rrweb) are rebuilt into an empty same-origin
   page whose sandbox has no allow-scripts, and every change is applied as time passes. Older recordings ("snap": whole-page
   HTML) load one snapshot per frame. A cursor and click ripples are drawn on top; seek bar, speed and skip-inactivity. */
(function () {
  var view = document.getElementById("rp-view"); if (!view) return;
  var base = view.getAttribute("data-src"), tq = view.getAttribute("data-tq") || "";
  var frame = document.getElementById("rp-frame"), stage = document.getElementById("rp-stage"), cursor = document.getElementById("rp-cursor"), msg = document.getElementById("rp-msg");
  var play = document.getElementById("rp-play"), seek = document.getElementById("rp-seek"), tlabel = document.getElementById("rp-time"), speed = document.getElementById("rp-speed"), skip = document.getElementById("rp-skip"), list = document.getElementById("rp-list");
  var events = [], dur = +seek.max || 0, now = 0, playing = false, last = 0, vw = 1280, vh = 800, dh = 800;
  var mode = null, shownSnap = -1, shellReady = false, trees = {}, loading = {}, built = { key: null, pos: -1 }, map = {};
  var SVG = "http://www.w3.org/2000/svg", BAD = { script: 1, iframe: 1, object: 1, embed: 1, frame: 1, frameset: 1, meta: 1, base: 1, template: 1, noscript: 1 };
  function fmt(ms) { var s = Math.floor(ms / 1000); return Math.floor(s / 60) + ":" + ("0" + (s % 60)).slice(-2); }
  function fit() {
    var scale = Math.min(view.clientWidth / vw, 1);
    frame.style.width = vw + "px"; frame.style.height = Math.max(dh, vh) + "px";
    stage.style.width = vw + "px"; stage.style.height = vh + "px"; stage.style.transform = "scale(" + scale + ")";
    view.style.height = Math.round(vh * scale) + "px";
  }
  function isKey(e) { return e.k === "snap" || e.k === "full"; }
  function state(t) {  // the keyframe, scroll, page height and pointer in effect at time t
    var s = { key: null, x: 0, y: 0, sx: 0, sy: 0, w: null, h: null, dh: null };
    for (var i = 0; i < events.length && events[i].t <= t; i++) {
      var e = events[i];
      if (isKey(e)) { s.key = e; s.w = e.w; s.h = e.h; s.dh = e.dh; }
      else if (e.k === "move" || e.k === "click") { s.x = e.x; s.y = e.y; }
      else if (e.k === "scroll") { s.sx = e.x; s.sy = e.y; if (e.dh) s.dh = e.dh; }
      else if (e.k === "m" && e.dh) s.dh = e.dh;
      else if (e.k === "resize") { s.w = e.w; s.h = e.h; }
    }
    return s;
  }
  // -- rebuilding recorded nodes (untrusted data: no scripts, frames, meta refresh, handlers or javascript: URLs) --
  function setAttr(el, name, v) {
    if (/^on/i.test(name) || name === "srcdoc" || (/^(href|src|action|formaction|xlink:href|data)$/i.test(name) && /^\s*(javascript|vbscript|data:text\/html)/i.test(v || ""))) return;
    try { el.setAttribute(name, v); } catch (e) { /* invalid attribute name */ }
  }
  function make(doc, n, ns) {
    if (n.x !== undefined) { var tn = doc.createTextNode(n.x); map[n.i] = tn; return tn; }
    var tag = String(n.n || ""); if (!tag || BAD[tag]) return null;
    if (tag === "link" && !/stylesheet|icon/i.test((n.a && n.a.rel) || "")) return null;
    var nns = tag === "svg" ? SVG : ns, el;
    try { el = nns ? doc.createElementNS(nns, tag) : doc.createElement(tag); } catch (e) { return null; }
    for (var k in (n.a || {})) setAttr(el, k, n.a[k]);
    (n.k || []).forEach(function (c) { var ch = make(doc, c, tag === "foreignObject" ? null : nns); if (ch) el.appendChild(ch); });
    map[n.i] = el; return el;
  }
  function buildFull(doc, tree, url) {
    map = {};
    var root = make(doc, tree, null); if (!root) return;
    doc.replaceChild(root, doc.documentElement);
    var head = doc.head || root.insertBefore(doc.createElement("head"), root.firstChild), b = doc.createElement("base");
    if (url) { b.setAttribute("href", url); head.insertBefore(b, head.firstChild); }
  }
  function apply(e) {
    var doc = frame.contentDocument;
    if (e.k === "m") {
      (e.kids || []).forEach(function (kv) {
        var p = map[kv[0]]; if (!p || p.nodeType !== 1) return;
        while (p.firstChild) p.removeChild(p.firstChild);
        var ns = p.namespaceURI === SVG && p.localName !== "foreignObject" ? SVG : null;
        (kv[1] || []).forEach(function (c) { var ch = make(doc, c, ns); if (ch) p.appendChild(ch); });
      });
      (e.at || []).forEach(function (a) { var el = map[a[0]]; if (!el || el.nodeType !== 1) return; if (a[2] === null) el.removeAttribute(a[1]); else setAttr(el, a[1], a[2]); });
      (e.tx || []).forEach(function (x) { var n = map[x[0]]; if (n && n.nodeType === 3) n.data = x[1]; });
    } else if (e.k === "in") {
      var el = map[e.i]; if (!el) return;
      if (el.tagName === "SELECT") el.selectedIndex = +e.v; else if (el.type === "checkbox" || el.type === "radio") el.checked = e.c; else el.value = e.v;
    }
  }
  function showFull(key, t) {
    if (mode !== "shell") {  // the sandbox flags apply on the next load, so set them before the src
      mode = "shell"; shellReady = false; built = { key: null, pos: -1 };
      frame.setAttribute("sandbox", "allow-same-origin");
      frame.onload = function () { shellReady = true; render(now); };
      frame.src = base + "/shell" + tq; return;
    }
    if (!shellReady) return;
    var tree = trees[key.i];
    if (!tree) {
      if (!loading[key.i]) { loading[key.i] = 1; fetch(base + "/full/" + key.i + tq, { credentials: "same-origin" }).then(function (r) { return r.json(); }).then(function (j) { trees[key.i] = j.tree; render(now); }); }
      return;
    }
    if (built.key !== key || (built.pos >= 0 && events[built.pos].t > t)) { buildFull(frame.contentDocument, tree, key.url); built = { key: key, pos: events.indexOf(key) }; }
    for (var i = built.pos + 1; i < events.length && events[i].t <= t && !isKey(events[i]); i++) { try { apply(events[i]); } catch (x) { /* one bad change must not stop playback */ } built.pos = i; }
  }
  function showSnap(key) {
    if (mode !== "snap") { mode = "snap"; shownSnap = -1; frame.onload = null; frame.setAttribute("sandbox", ""); }
    if (key.i !== shownSnap) { shownSnap = key.i; frame.src = base + "/frame/" + key.i + tq; }
  }
  function render(t) {
    var s = state(t);
    if (!s.key) { msg.hidden = false; msg.textContent = "No snapshot yet at this point."; return; }
    msg.hidden = true;
    vw = s.w || vw; vh = s.h || vh; dh = s.dh || vh;
    if (s.key.k === "full") showFull(s.key, t); else showSnap(s.key);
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
      var nx = events.find(function (e) { return e.t > prev; });
      if (nx && nx.t - prev > 3000 && now < nx.t) now = nx.t - 200;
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
    var prevUrl = null, lastIn = -1e9;
    events.forEach(function (e) {
      if (e.k === "move" || e.k === "scroll" || e.k === "resize" || e.k === "m") return;
      if (e.k === "in") { if (e.t - lastIn < 2000) return; lastIn = e.t; }  // one "Input" row per burst of typing
      var label = isKey(e) ? (e.url !== prevUrl ? "Page " + (e.url || "") : null) : null;
      if (isKey(e)) { if (!label) return; prevUrl = e.url; }
      var li = document.createElement("li"), b = document.createElement("button");
      b.type = "button"; b.className = "linkbtn rpev " + e.k;
      b.textContent = fmt(e.t) + "  " + (label ? label : e.k === "click" ? "Click" : e.k === "in" ? "Input" : e.k === "nav" ? "Navigate " + (e.url || "") : "Error: " + (e.message || ""));
      b.addEventListener("click", function () { now = e.t; render(now); });
      li.appendChild(b); list.appendChild(li);
    });
    render(0);
  }).catch(function () { msg.hidden = false; msg.textContent = "The recording could not be loaded."; });
})();
