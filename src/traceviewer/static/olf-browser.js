/* openlogfire browser monitoring. Add to your pages:
 *   <script src="https://YOUR-VIEWER/static/olf-browser.js" data-endpoint="https://YOUR-INGEST/v1/browser" data-token="olf_pub_..." defer></script>
 * Sends page loads, Core Web Vitals (LCP, INP, CLS, FCP, TTFB), JavaScript errors and fetch() calls. URLs are sent without their
 * query string or fragment, so tokens in them stay in the browser. No cookies, no dependencies.
 * Add data-replay="on" to record session replays: a snapshot of the page and then every change to it, like rrweb (every input
 * value and anything marked data-olf-mask is masked, scripts are removed), plus pointer, click, scroll and navigation events.
 * Elements marked data-olf-block are left out. */
(function () {
  var me = document.currentScript; if (!me) return;
  var endpoint = me.getAttribute("data-endpoint"), token = me.getAttribute("data-token");
  if (!endpoint || !token) return;
  var target = endpoint + (endpoint.indexOf("?") < 0 ? "?" : "&") + "token=" + encodeURIComponent(token);
  var session; try { session = sessionStorage.getItem("olf.sid"); if (!session) { session = Math.random().toString(36).slice(2, 12); sessionStorage.setItem("olf.sid", session); } } catch (e) { session = "anon"; }
  var clean = function (u) { try { var x = new URL(u, location.href); return x.origin + x.pathname; } catch (e) { return String(u).split(/[?#]/)[0]; } };
  var queue = [];
  function add(kind, name, value, attrs) { queue.push({ kind: kind, name: name, value: value, url: clean(location.href), session: session, attrs: attrs || {} }); if (queue.length >= 50) flush(); }
  function flush() {
    if (!queue.length) return;
    var body = JSON.stringify(queue.splice(0, 200));
    try { if (navigator.sendBeacon && navigator.sendBeacon(target, new Blob([body], { type: "text/plain" }))) return; } catch (e) {}
    try { realFetch(target, { method: "POST", body: body, headers: { "content-type": "text/plain" }, keepalive: true, mode: "cors" }); } catch (e) {}
  }
  setInterval(flush, 5000);
  document.addEventListener("visibilitychange", function () { if (document.visibilityState === "hidden") { report(); flush(); } });
  // page load + TTFB
  addEventListener("load", function () {
    setTimeout(function () {
      var n = performance.getEntriesByType && performance.getEntriesByType("navigation")[0];
      if (n) { add("page", document.title.slice(0, 200), Math.round(n.loadEventEnd || n.duration)); add("vital", "TTFB", Math.round(n.responseStart)); }
      else add("page", document.title.slice(0, 200), null);
    }, 0);
  });
  // vitals
  var lcp = null, cls = 0, inp = 0, sent = false;
  function observe(type, fn) { try { new PerformanceObserver(function (l) { l.getEntries().forEach(fn); }).observe({ type: type, buffered: true }); } catch (e) {} }
  observe("paint", function (e) { if (e.name === "first-contentful-paint") add("vital", "FCP", Math.round(e.startTime)); });
  observe("largest-contentful-paint", function (e) { lcp = e.startTime; });
  observe("layout-shift", function (e) { if (!e.hadRecentInput) cls += e.value; });
  observe("event", function (e) { if (e.interactionId && e.duration > inp) inp = e.duration; });
  function report() {
    if (sent) return; sent = true;
    if (lcp !== null) add("vital", "LCP", Math.round(lcp));
    add("vital", "CLS", Math.round(cls * 1000) / 1000);
    if (inp) add("vital", "INP", Math.round(inp));
  }
  // errors
  addEventListener("error", function (e) { add("error", String(e.message || "Error").slice(0, 300), null, { stack: e.error && e.error.stack ? String(e.error.stack) : "", source: clean(e.filename || "") }); });
  addEventListener("unhandledrejection", function (e) { var r = e.reason || {}; add("error", String(r.message || r).slice(0, 300), null, { stack: r.stack ? String(r.stack) : "", kind: "unhandledrejection" }); });
  // fetch
  var realFetch = window.fetch ? window.fetch.bind(window) : null;
  if (realFetch) window.fetch = function (input, init) {
    var url = typeof input === "string" ? input : (input && input.url) || "", method = (init && init.method) || (input && input.method) || "GET", t0 = performance.now();
    if (url.indexOf(endpoint) === 0) return realFetch(input, init);
    return realFetch(input, init).then(function (r) { add("request", clean(url), Math.round(performance.now() - t0), { method: method.toUpperCase(), status: String(r.status) }); return r; },
      function (err) { add("request", clean(url), Math.round(performance.now() - t0), { method: method.toUpperCase(), status: "0" }); throw err; });
  };

  // session replay (opt-in)
  if (/^(on|true|1)$/i.test(me.getAttribute("data-replay") || "")) (function () {
    var rtarget = endpoint.replace(/\/v1\/browser(\?|$)/, "/v1/replay$1") + (endpoint.indexOf("?") < 0 ? "?" : "&") + "token=" + encodeURIComponent(token);
    var t0 = Date.now(), events = [], bytes = 0, stopped = false, ids = new WeakMap(), next = 1, lastFull = 0, dirty = false;
    var SKIP = { SCRIPT: 1, NOSCRIPT: 1, IFRAME: 1, OBJECT: 1, EMBED: 1, FRAME: 1, TEMPLATE: 1 };
    function push(e) { e.t = Date.now() - t0; events.push(e); }
    function id(n) { var i = ids.get(n); if (!i) { i = next++; ids.set(n, i); } return i; }
    function masked(n) { return !!(n && n.closest && n.closest("[data-olf-mask]")); }
    function dots(v) { return v ? "•".repeat(Math.min(String(v).length, 40)) : ""; }
    function attrValue(el, name, v) {
      if (name === "value" && /^(INPUT|TEXTAREA|SELECT|OPTION)$/.test(el.tagName) && el.type !== "checkbox" && el.type !== "radio" && el.type !== "submit" && el.type !== "button") return dots(v);
      return v;
    }
    // One node as {i, n: tag, a: attrs, k: children} or {i, x: text}. Inputs are masked; scripts, frames and on* handlers dropped.
    function ser(n) {
      if (n.nodeType === 3) { var p = n.parentNode; return { i: id(n), x: masked(p) ? (n.data.trim() ? "•••" : n.data) : p && p.tagName === "TEXTAREA" ? dots(n.data) : n.data }; }
      if (n.nodeType !== 1 || SKIP[n.tagName] || n.hasAttribute("data-olf-block")) return null;
      var a = {}, k = [];
      for (var j = 0; j < n.attributes.length; j++) { var at = n.attributes[j]; if (!/^on/i.test(at.name)) a[at.name] = attrValue(n, at.name, at.value); }
      if (n.tagName === "INPUT") { if (n.type === "checkbox" || n.type === "radio") { if (n.checked) a.checked = ""; else delete a.checked; } else if (n.value) a.value = dots(n.value); }
      if (n.tagName === "TEXTAREA") { k.push({ i: id(n) * -1, x: dots(n.value) }); }
      else if (n.tagName === "STYLE" && !n.textContent && n.sheet) {  // CSS-in-JS rules live only in the CSSOM
        try { k.push({ i: -id(n), x: Array.prototype.map.call(n.sheet.cssRules, function (r) { return r.cssText; }).join("\n") }); } catch (e) {}
      } else for (var c = n.firstChild; c; c = c.nextSibling) { var s = ser(c); if (s) k.push(s); }
      return { i: id(n), n: n.tagName.toLowerCase(), a: a, k: k };
    }
    function dh() { return Math.max(document.documentElement.scrollHeight, document.body ? document.body.scrollHeight : 0); }
    function full() {
      if (stopped) return;
      var tree; try { tree = ser(document.documentElement); } catch (e) { return; }
      var size = JSON.stringify(tree).length; if (size > 1900000) return;
      lastFull = Date.now(); dirty = false;
      push({ k: "full", tree: tree, w: innerWidth, h: innerHeight, dh: dh(), url: clean(location.href) });
      push({ k: "scroll", x: Math.round(scrollX), y: Math.round(scrollY), dh: dh() });
    }
    // Incremental changes. A parent whose children changed is sent with all its children again (ids are kept for nodes
    // that already had one), which keeps the order right without tracking every insert.
    function observe(records) {
      if (stopped) return;
      var kids = [], parents = [], at = [], tx = [];
      records.forEach(function (r) {
        var t = r.target;
        if (!t.isConnected || (t.closest && t.closest("[data-olf-block]"))) return;
        if (r.type === "childList") { if (ids.has(t) && parents.indexOf(t) < 0) parents.push(t); }
        else if (r.type === "attributes" && ids.has(t) && !/^on/i.test(r.attributeName)) { var v = t.getAttribute(r.attributeName); at.push([ids.get(t), r.attributeName, v == null ? null : attrValue(t, r.attributeName, v)]); }
        else if (r.type === "characterData" && ids.has(t)) { tx.push([ids.get(t), masked(t.parentNode) ? "•••" : t.data]); }
      });
      parents = parents.filter(function (p) { return !parents.some(function (q) { return q !== p && q.contains(p); }); });
      parents.forEach(function (p) { var s = ser(p); if (s) kids.push([s.i, s.k]); });
      if (kids.length || at.length || tx.length) {
        var e = { k: "m", dh: dh() }; if (kids.length) e.kids = kids; if (at.length) e.at = at; if (tx.length) e.tx = tx;
        if (JSON.stringify(e).length > 500000) { full(); return; }  // a huge change: a fresh snapshot is smaller to replay
        push(e); dirty = true;
      }
    }
    function onInput(ev) {
      var el = ev.target; if (!el || !ids.has(el) || !/^(INPUT|TEXTAREA|SELECT)$/.test(el.tagName)) return;
      push({ k: "in", i: ids.get(el), v: el.tagName === "SELECT" ? String(el.selectedIndex) : (el.type === "checkbox" || el.type === "radio") ? "" : dots(el.value), c: !!el.checked });
    }
    addEventListener("input", onInput, true); addEventListener("change", onInput, true);
    setInterval(function () { if (dirty && Date.now() - lastFull > 60000) full(); }, 5000);  // keyframes for fast seeking
    function send(final) {
      if (!events.length || stopped) return;
      var batch = events.splice(0, events.length), body = JSON.stringify({ session: session, ua: navigator.userAgent.slice(0, 300), events: batch });
      bytes += body.length; if (bytes > 28000000) stopped = true;
      try { realFetch(rtarget, { method: "POST", body: body, headers: { "content-type": "text/plain" }, keepalive: final && body.length < 60000, mode: "cors" }); } catch (e) {}
    }
    var moveAt = 0;
    addEventListener("mousemove", function (e) { var n = Date.now(); if (n - moveAt > 100) { moveAt = n; push({ k: "move", x: e.clientX, y: e.clientY }); } }, { passive: true });
    addEventListener("click", function (e) { push({ k: "click", x: e.clientX, y: e.clientY }); }, true);
    var scrollAt = 0;
    addEventListener("scroll", function () { var n = Date.now(); if (n - scrollAt > 150) { scrollAt = n; push({ k: "scroll", x: Math.round(scrollX), y: Math.round(scrollY), dh: dh() }); } }, { passive: true });
    addEventListener("resize", function () { push({ k: "resize", w: innerWidth, h: innerHeight }); });
    addEventListener("error", function (e) { push({ k: "error", message: String(e.message || "Error").slice(0, 300) }); });
    addEventListener("popstate", function () { push({ k: "nav", url: clean(location.href) }); });
    function begin() { full(); try { new MutationObserver(observe).observe(document.documentElement, { childList: true, subtree: true, attributes: true, characterData: true }); } catch (e) {} }
    if (document.readyState === "loading") addEventListener("DOMContentLoaded", begin); else begin();
    setInterval(function () { send(false); }, 5000);
    document.addEventListener("visibilitychange", function () { if (document.visibilityState === "hidden") send(true); });
    addEventListener("pagehide", function () { send(true); });
  })();
})();
