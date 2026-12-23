// Every page: send the CSRF token with same-origin writes (cookie-authenticated API calls need X-CSRF-Token),
// and submit forms whose <select data-autosubmit> changed (the CSP forbids inline handlers).
(function () {
  var m = document.querySelector('meta[name="csrf-token"]');
  var orig = window.fetch;
  if (m && orig) {
    window.fetch = function (input, init) {
      init = init || {};
      var method = (init.method || (input && input.method) || "GET").toUpperCase();
      if (method !== "GET" && method !== "HEAD") {
        var url = new URL(typeof input === "string" ? input : input.url, location.href);
        if (url.origin === location.origin) {
          var h = new Headers(init.headers || (input && input.headers) || {});
          if (!h.has("X-CSRF-Token")) h.set("X-CSRF-Token", m.content);
          init.headers = h;
        }
      }
      return orig.call(this, input, init);
    };
  }
  document.addEventListener("change", function (e) {
    var f = e.target;
    if (f && f.hasAttribute && f.hasAttribute("data-load-into") && f.files && f.files[0]) {
      var box = document.getElementById(f.getAttribute("data-load-into")), file = f.files[0], r = new FileReader();
      r.onload = function () {
        if (box) box.value = r.result;
        var fmt = document.getElementById("import-format"), ext = (file.name.split(".").pop() || "").toLowerCase();
        if (fmt) fmt.value = ext === "csv" ? "csv" : ext === "json" ? "json" : ext === "jsonl" || ext === "ndjson" ? "jsonl" : "auto";
      };
      r.readAsText(file);
    }
    var sel = e.target;
    if (sel && sel.hasAttribute && sel.hasAttribute("data-presets") && sel.form) {
      var url = sel.form.querySelector('input[name="base_url"]'), opt = sel.options[sel.selectedIndex];
      if (url && opt) url.value = opt.getAttribute("data-url") || "";
    }
    var t = e.target;
    if (t && t.hasAttribute && t.hasAttribute("data-autosubmit") && t.form) t.form.submit();
  });

  // sidebar collapse (Ctrl+B) and the "Search or jump to" palette (Ctrl+K)
  try { if (localStorage.getItem("olf.side") === "collapsed") document.body.classList.add("side-collapsed"); } catch (e) { /* storage may be blocked */ }
  function toggleSide() {
    var on = document.body.classList.toggle("side-collapsed");
    try { localStorage.setItem("olf.side", on ? "collapsed" : "expanded"); } catch (e) { /* ignore */ }
  }
  var mb = document.getElementById("menu-btn");  // phone widths: the sidebar is a drawer behind this button
  if (mb) mb.addEventListener("click", function () { mb.setAttribute("aria-expanded", document.body.classList.toggle("nav-open")); });
  var cmd = document.getElementById("cmdk"), q = document.getElementById("cmdk-q"), list = document.getElementById("cmdk-list"), items = [], sel = 0;
  function entries() {
    var out = [], seen = {};
    Array.prototype.forEach.call(document.querySelectorAll(".side a.nl, .topbar a.tb-link, .swt .menu a, .side .proj .menu a"), function (a) {
      var label = (a.textContent || "").replace(/\s+/g, " ").trim(), href = a.getAttribute("href");
      if (!label || !href || seen[href + label]) return; seen[href + label] = 1;
      var g = a.closest(".ngrp"); out.push({ label: label, href: href, group: g ? g.querySelector("summary .t").textContent : a.closest(".proj,.org") ? "Switch" : "Go to" });
    });
    return out;
  }
  function draw() {
    var needle = q.value.trim().toLowerCase(); list.textContent = "";
    items = entries().filter(function (e) { return !needle || (e.label + " " + e.group).toLowerCase().indexOf(needle) >= 0; });
    if (sel >= items.length) sel = 0;
    items.forEach(function (e, i) {
      var li = document.createElement("li"), s = document.createElement("span"), g = document.createElement("small");
      s.textContent = e.label; g.textContent = e.group; li.setAttribute("role", "option"); li.setAttribute("aria-selected", i === sel ? "true" : "false");
      li.appendChild(s); li.appendChild(g); li.addEventListener("click", function () { location.href = e.href; });
      li.addEventListener("mousemove", function () { sel = i; mark(); }); list.appendChild(li);
    });
  }
  function mark() { Array.prototype.forEach.call(list.children, function (li, i) { li.setAttribute("aria-selected", i === sel ? "true" : "false"); }); }
  function openCmd() { if (!cmd) return; cmd.hidden = false; q.value = ""; sel = 0; draw(); q.focus(); }
  function closeCmd() { if (cmd) cmd.hidden = true; }
  var ob = document.getElementById("cmdk-open"); if (ob) ob.addEventListener("click", openCmd);
  var tg = document.getElementById("side-toggle"); if (tg) tg.addEventListener("click", toggleSide);
  if (cmd) {
    cmd.addEventListener("mousedown", function (e) { if (e.target === cmd) closeCmd(); });
    q.addEventListener("input", function () { sel = 0; draw(); });
    q.addEventListener("keydown", function (e) {
      if (e.key === "ArrowDown") { e.preventDefault(); sel = Math.min(sel + 1, items.length - 1); mark(); }
      else if (e.key === "ArrowUp") { e.preventDefault(); sel = Math.max(sel - 1, 0); mark(); }
      else if (e.key === "Enter" && items[sel]) { e.preventDefault(); location.href = items[sel].href; }
    });
  }
  document.addEventListener("keydown", function (e) {
    var k = e.key.toLowerCase(), mod = e.ctrlKey || e.metaKey;
    if (mod && k === "k") { e.preventDefault(); if (cmd && !cmd.hidden) closeCmd(); else openCmd(); }
    else if (mod && k === "b") { e.preventDefault(); toggleSide(); }
    else if (e.key === "Escape" && cmd && !cmd.hidden) closeCmd();
  });
})();

// Hover prefetch: warm the next page while the pointer is still on the link, so the click lands almost instantly (links are plain GET pages).
(() => {
  const seen = new Set();
  document.addEventListener("pointerover", (e) => {
    const a = e.target.closest && e.target.closest("a[href]");
    if (!a || a.origin !== location.origin || a.target === "_blank" || a.hasAttribute("download") || seen.has(a.href) || a.href === location.href) return;
    if (/\/(logout|delete|revoke|rotate)\b/.test(a.pathname)) return;
    seen.add(a.href);
    const l = document.createElement("link");
    l.rel = "prefetch"; l.href = a.href;
    document.head.appendChild(l);
  }, { passive: true });
})();

// [data-toggle] buttons show/hide their target; [data-filter] inputs filter a table body's rows; "/" focuses the [data-slash] input.
(function () {
  document.addEventListener("click", function (e) {
    var b = e.target.closest && e.target.closest("[data-toggle]");
    if (!b) return;
    var t = document.querySelector(b.getAttribute("data-toggle"));
    if (!t) return;
    t.hidden = !t.hidden;
    if (!t.hidden) { var f = t.querySelector("input:not([type=hidden]),textarea,select"); if (f) f.focus(); }
  });
  document.addEventListener("input", function (e) {
    var i = e.target;
    if (!i.getAttribute || !i.getAttribute("data-filter")) return;
    var needle = i.value.toLowerCase(), body = document.querySelector(i.getAttribute("data-filter"));
    if (body) Array.prototype.forEach.call(body.rows, function (r) { r.hidden = !!needle && r.textContent.toLowerCase().indexOf(needle) < 0; });
  });
  // <select data-age="#rows"> hides rows whose data-ts (epoch seconds) is older than the chosen number of seconds ("0" = all time).
  document.addEventListener("change", function (e) {
    var sel = e.target, body = sel.getAttribute && sel.getAttribute("data-age") && document.querySelector(sel.getAttribute("data-age"));
    if (!body) return;
    var cut = Number(sel.value) ? Date.now() / 1000 - Number(sel.value) : 0;
    Array.prototype.forEach.call(body.rows, function (r) { r.classList.toggle("aged", !!cut && Number(r.dataset.ts) < cut); });
  });
  // <button data-showpaused="#rows"> reveals rows marked .pausedrow (hidden by default).
  document.addEventListener("click", function (e) {
    var b = e.target.closest && e.target.closest("[data-showpaused]");
    var body = b && document.querySelector(b.getAttribute("data-showpaused"));
    if (!body) return;
    var on = body.classList.toggle("showpaused"); b.setAttribute("aria-pressed", on);
  });
  document.addEventListener("keydown", function (e) {
    if (e.key !== "/" || e.ctrlKey || e.metaKey || e.altKey) return;
    if (/INPUT|TEXTAREA|SELECT/.test((document.activeElement && document.activeElement.tagName) || "")) return;
    var s = document.querySelector("[data-slash]");
    if (s) { e.preventDefault(); s.focus(); }
  });
})();
// form[data-confirm]: ask before submitting (used by destructive buttons).
document.addEventListener("submit", function (e) {
  var f = e.target; if (f && f.dataset && f.dataset.confirm && !window.confirm(f.dataset.confirm)) e.preventDefault();
}, true);
