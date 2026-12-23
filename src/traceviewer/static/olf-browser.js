/* openlogfire browser monitoring. Add to your pages:
 *   <script src="https://YOUR-VIEWER/static/olf-browser.js" data-endpoint="https://YOUR-INGEST/v1/browser" data-token="olf_pub_..." defer></script>
 * Sends page loads, Core Web Vitals (LCP, INP, CLS, FCP, TTFB), JavaScript errors and fetch() calls. URLs are sent without their
 * query string or fragment, so tokens in them stay in the browser. No cookies, no dependencies. */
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
})();
