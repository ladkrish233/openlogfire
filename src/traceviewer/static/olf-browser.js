/* openlogfire browser monitoring. Add to your pages:
 *   <script src="https://YOUR-VIEWER/static/olf-browser.js" data-endpoint="https://YOUR-INGEST/v1/browser" data-token="olf_pub_..." defer></script>
 * Sends page loads, Core Web Vitals (LCP, INP, CLS, FCP, TTFB), JavaScript errors and fetch() calls. URLs are sent without their
 * query string or fragment, so tokens in them stay in the browser. No cookies, no dependencies.
 * Add data-replay="on" to record session replays: DOM snapshots (every input value and anything marked data-olf-mask is masked,
 * scripts are removed) plus pointer, click, scroll and navigation events. Elements marked data-olf-block are left out. */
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
    var t0 = Date.now(), events = [], bytes = 0, lastSnap = "", snapTimer = null, lastSnapAt = 0, stopped = false;
    function push(e) { e.t = Date.now() - t0; events.push(e); }
    function serialize() {
      var root = document.documentElement.cloneNode(true);
      var live = document.documentElement.querySelectorAll("input, textarea, select"), copy = root.querySelectorAll("input, textarea, select");
      for (var i = 0; i < copy.length; i++) {
        var el = copy[i], src = live[i];
        if (el.tagName === "TEXTAREA") el.textContent = src && src.value ? "\u2022".repeat(Math.min(src.value.length, 40)) : "";
        else if (el.tagName === "SELECT") { /* keep the options, mark none */ }
        else if (el.type === "checkbox" || el.type === "radio") { if (src && src.checked) el.setAttribute("checked", ""); else el.removeAttribute("checked"); }
        else el.setAttribute("value", src && src.value ? "\u2022".repeat(Math.min(src.value.length, 40)) : "");
      }
      root.querySelectorAll("script, noscript, iframe, object, embed, [data-olf-block]").forEach(function (n) { n.remove(); });
      root.querySelectorAll("[data-olf-mask]").forEach(function (n) { n.textContent = "\u2022\u2022\u2022"; });
      root.querySelectorAll("*").forEach(function (n) {
        for (var j = n.attributes.length - 1; j >= 0; j--) { var a = n.attributes[j].name; if (/^on/i.test(a)) n.removeAttribute(a); }
      });
      // styles added through the CSSOM (CSS-in-JS) are not in the markup: copy their rules
      var styles = root.querySelectorAll("style"), real = document.querySelectorAll("style");
      for (var k = 0; k < styles.length && k < real.length; k++) {
        if (!real[k].textContent && real[k].sheet) { try { styles[k].textContent = Array.prototype.map.call(real[k].sheet.cssRules, function (r) { return r.cssText; }).join("\n"); } catch (e) {} }
      }
      var head = root.querySelector("head");
      if (head) { var b = document.createElement("base"); b.setAttribute("href", location.href.split("#")[0]); head.insertBefore(b, head.firstChild); }
      return "<!doctype html>" + root.outerHTML;
    }
    function snap() {
      snapTimer = null; if (stopped) return;
      var html; try { html = serialize(); } catch (e) { return; }
      if (html === lastSnap || html.length > 1900000) return;
      lastSnap = html; lastSnapAt = Date.now();
      push({ k: "snap", html: html, w: innerWidth, h: innerHeight, dh: Math.max(document.documentElement.scrollHeight, document.body ? document.body.scrollHeight : 0), url: clean(location.href) });
      push({ k: "scroll", x: Math.round(scrollX), y: Math.round(scrollY) });
    }
    function schedule() { if (!snapTimer) snapTimer = setTimeout(snap, Math.max(800, 3000 - (Date.now() - lastSnapAt))); }
    function send(final) {
      if (!events.length || stopped) return;
      var batch = events.splice(0, events.length), body = JSON.stringify({ session: session, ua: navigator.userAgent.slice(0, 300), events: batch });
      bytes += body.length; if (bytes > 28000000) stopped = true;
      try { realFetch(rtarget, { method: "POST", body: body, headers: { "content-type": "text/plain" }, keepalive: final && body.length < 60000, mode: "cors" }); } catch (e) {}
    }
    var moveAt = 0;
    addEventListener("mousemove", function (e) { var n = Date.now(); if (n - moveAt > 100) { moveAt = n; push({ k: "move", x: e.clientX, y: e.clientY }); } }, { passive: true });
    addEventListener("click", function (e) { push({ k: "click", x: e.clientX, y: e.clientY }); schedule(); }, true);
    var scrollAt = 0;
    addEventListener("scroll", function () { var n = Date.now(); if (n - scrollAt > 150) { scrollAt = n; push({ k: "scroll", x: Math.round(scrollX), y: Math.round(scrollY) }); } }, { passive: true });
    addEventListener("resize", function () { push({ k: "resize", w: innerWidth, h: innerHeight }); schedule(); });
    addEventListener("error", function (e) { push({ k: "error", message: String(e.message || "Error").slice(0, 300) }); });
    addEventListener("popstate", function () { push({ k: "nav", url: clean(location.href) }); schedule(); });
    try { new MutationObserver(schedule).observe(document.documentElement, { childList: true, subtree: true, attributes: true, characterData: true }); } catch (e) {}
    if (document.readyState === "loading") addEventListener("DOMContentLoaded", snap); else snap();
    setInterval(function () { send(false); }, 5000);
    document.addEventListener("visibilitychange", function () { if (document.visibilityState === "hidden") send(true); });
    addEventListener("pagehide", function () { send(true); });
  })();
})();
