/* Account preferences: the server's copy (in <head>) wins over this browser's; changes to these keys go back to the account,
   so favorites, What's new, log columns, Playground settings and the theme follow the user like in Logfire. */
(function () {
  var el = document.getElementById("olf-prefs"); if (!el || !window.localStorage) return;
  var KEYS = ["olf.favs", "olf.news.read", "olf.news.hide", "olf.logcols", "olf.pg.settings", "olf.pgstyle", "olf.theme", "olf.side", "olf.live.saved", "olf.tz"];
  var server; try { server = JSON.parse(el.textContent) || {}; } catch (e) { return; }
  var proto = Storage.prototype, set = proto.setItem, rm = proto.removeItem;
  function push(k, v) {
    var m = document.querySelector('meta[name="csrf-token"]');
    fetch("/api/prefs/" + encodeURIComponent(k), { method: "PUT", credentials: "same-origin", keepalive: true, body: v == null ? "" : String(v),
      headers: { "content-type": "text/plain", "X-CSRF-Token": m ? m.content : "" } }).catch(function () { /* stays in this browser */ });
  }
  try {
    KEYS.forEach(function (k) {
      if (Object.prototype.hasOwnProperty.call(server, k)) { if (localStorage.getItem(k) !== server[k]) set.call(localStorage, k, server[k]); }
      else if (localStorage.getItem(k) != null) push(k, localStorage.getItem(k));  // first visit with the account: bring this browser's choice along
    });
  } catch (e) { return; }
  proto.setItem = function (k, v) { set.call(this, k, v); if (this === window.localStorage && KEYS.indexOf(k) >= 0) push(k, v); };
  proto.removeItem = function (k) { rm.call(this, k); if (this === window.localStorage && KEYS.indexOf(k) >= 0) push(k, null); };
})();
/* Theme: "light" or "dark" is remembered in this browser; "" follows the system. Loaded in <head> so there is no flash. */
(function () {
  var root = document.documentElement, KEY = "olf.theme", fixed = root.getAttribute("data-theme");  // ?theme= from the server wins
  function saved() { try { return localStorage.getItem(KEY) || ""; } catch (e) { return ""; } }
  function apply(v) { if (v === "light" || v === "dark") root.setAttribute("data-theme", v); else if (!fixed) root.removeAttribute("data-theme"); }
  if (!fixed) apply(saved());
  document.addEventListener("DOMContentLoaded", function () {
    var buttons = document.querySelectorAll("[data-set-theme]"), name = document.getElementById("theme-name");
    function mark() {
      var v = saved();
      Array.prototype.forEach.call(buttons, function (b) { b.setAttribute("aria-pressed", String(b.getAttribute("data-set-theme") === v)); });
      if (name) name.textContent = v === "light" ? "Light" : v === "dark" ? "Dark" : "System";
    }
    Array.prototype.forEach.call(buttons, function (b) {
      b.addEventListener("click", function () {
        var v = b.getAttribute("data-set-theme");
        try { if (v) localStorage.setItem(KEY, v); else localStorage.removeItem(KEY); } catch (e) {}
        apply(v); mark();
      });
    });
    mark();
  });
})();

/* Time zone, as Logfire shows times: the browser's own zone, or UTC if picked in the profile menu (olf.tz = "utc"). The server
   formats times with the olf_tz cookie; when the zone changes, reload once so this page is shown in it too. */
(function () {
  var mode = "local"; try { mode = localStorage.getItem("olf.tz") || "local"; } catch (e) { /* default */ }
  var zone = "UTC";
  if (mode !== "utc") { try { zone = Intl.DateTimeFormat().resolvedOptions().timeZone || "UTC"; } catch (e) { zone = "UTC"; } }
  var m = document.cookie.match(/(?:^|; )olf_tz=([^;]*)/), had = m ? decodeURIComponent(m[1]) : null;
  window.olfTimeZone = zone;
  if (had !== zone) {
    document.cookie = "olf_tz=" + encodeURIComponent(zone) + "; path=/; max-age=31536000; samesite=lax";
    var key = "olf.tz.reloaded";
    try { if (sessionStorage.getItem(key) !== zone) { sessionStorage.setItem(key, zone); location.reload(); } } catch (e) { /* shown next page */ }
  }
  document.addEventListener("DOMContentLoaded", function () {
    var buttons = document.querySelectorAll("[data-set-tz]");
    buttons.forEach(function (b) {
      b.setAttribute("aria-pressed", String(b.getAttribute("data-set-tz") === mode));
      b.addEventListener("click", function () { try { localStorage.setItem("olf.tz", b.getAttribute("data-set-tz")); } catch (e) { return; } location.reload(); });
    });
  });
})();
