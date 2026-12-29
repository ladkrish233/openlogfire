// olfJSON(response) -> {ok, j}: never throws on a non-JSON body (a proxy's error page, a crash) and always gives j.detail as
// readable text (FastAPI sends a list for invalid input), so pages show a sentence, not [object Object] or nothing.
window.olfJSON = function (r) {
  return r.text().then(function (t) {
    var j;
    try { j = t ? JSON.parse(t) : {}; } catch (e) { j = {}; }
    if (j === null || typeof j !== "object" || Array.isArray(j)) j = { data: j };
    if (!r.ok) {
      var d = j.detail;
      if (Array.isArray(d)) d = d.map(function (x) { return (x && x.msg) || String(x); }).join("; ");
      else if (d && typeof d === "object") d = d.message || JSON.stringify(d);
      j.detail = d || (r.status === 401 ? "Please sign in again." : r.status === 403 ? "You do not have access to do that." :
        r.status >= 500 ? "The server could not do that (" + r.status + "). Try again in a moment." : "The request failed (" + r.status + ").");
    }
    return { ok: r.ok, j: j };
  });
};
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
    if (t && t.hasAttribute && t.hasAttribute("data-autosubmit") && t.form) t.form.requestSubmit();
  });

  // sidebar collapse (Ctrl+B) and the "Search or jump to" palette (Ctrl+K)
  try { if (localStorage.getItem("olf.side") === "collapsed") document.body.classList.add("side-collapsed"); } catch (e) { /* storage may be blocked */ }
  function toggleSide() {
    var on = document.body.classList.toggle("side-collapsed");
    try { localStorage.setItem("olf.side", on ? "collapsed" : "expanded"); } catch (e) { /* ignore */ }
  }
  var mb = document.getElementById("menu-btn");  // phone widths: the sidebar is a drawer behind this button
  if (mb) mb.addEventListener("click", function () { mb.setAttribute("aria-expanded", document.body.classList.toggle("nav-open")); });
  var cmd = document.getElementById("cmdk"), q = document.getElementById("cmdk-q"), list = document.getElementById("cmdk-list"), prev = document.getElementById("cmdk-prev"), items = [], sel = 0, remote = [], rq = "", timer = null;
  var base = (location.pathname.match(/^\/o\/[^/]+\/p\/[^/]+/) || [""])[0], tok = new URLSearchParams(location.search).get("token");
  function pages() {  // every sidebar / top bar / menu link, grouped like the sidebar
    var out = [], seen = {};
    Array.prototype.forEach.call(document.querySelectorAll(".side a.nl, .topbar a.tb-link, .swt .menu a, .side .proj .menu a"), function (a) {
      var label = (a.textContent || "").replace(/\s+/g, " ").trim(), href = a.getAttribute("href");
      if (!label || !href || seen[href + label] || a.closest("#news")) return; seen[href + label] = 1;
      var g = a.closest(".ngrp"); out.push({ label: label.replace(/(Beta|New)$/, ""), href: href, group: g ? g.querySelector("summary .t").textContent : a.closest(".proj,.org") ? "Switch to" : "Go to page", sub: "Page" });
    });
    return out;
  }
  function setTheme(v) { try { if (v) localStorage.setItem("olf.theme", v); else localStorage.removeItem("olf.theme"); } catch (e) { /* ignore */ } if (v) document.documentElement.setAttribute("data-theme", v); else document.documentElement.removeAttribute("data-theme"); }
  function recentQueries(needle) {
    var out = [];
    try { Object.keys(localStorage).filter(function (k) { return k.indexOf("olf.livehist:") === 0; }).forEach(function (k) {
      (JSON.parse(localStorage.getItem(k)) || []).forEach(function (h) { if ((!needle || h.toLowerCase().indexOf(needle) >= 0) && out.length < 4) out.push({ label: h, group: "Recent queries", sub: "Filter Live", href: k.slice(13) + "/?sql=" + encodeURIComponent(h) }); });
    }); } catch (e) { /* ignore */ }
    return out;
  }
  function entries() {
    var raw = q.value.trim(), needle = raw.toLowerCase(), all = pages();
    if (raw.charAt(0) === "!") {  // "!" runs an SQL filter in Live, like Logfire's Run Query
      var sqlq = raw.slice(1).trim();
      return [{ label: sqlq ? "Run query: " + sqlq : "Type an SQL condition after !", group: "Run query", sub: "Live", href: sqlq ? base + "/?sql=" + encodeURIComponent(sqlq) + (tok ? "&token=" + tok : "") : null }];
    }
    if (!needle) {
      var live = all.filter(function (e) { return e.label === "Live"; }).slice(0, 1).map(function (e) { return Object.assign({}, e, { group: "Project" }); });
      var favs = Array.prototype.map.call(document.querySelectorAll("#favs a.nl"), function (a) { return { label: a.textContent.replace(/\s+/g, " ").trim(), href: a.getAttribute("href"), group: "Favorites", sub: "Page" }; });
      var visits = {}; try { visits = JSON.parse(localStorage.getItem("olf.visits") || "{}"); } catch (e) { /* ignore */ }
      var recent = Object.keys(visits).sort(function (x, y) { return visits[y] - visits[x]; }).slice(0, 3).map(function (path) { var m = all.filter(function (e) { return e.href.split("?")[0].replace(base, "") === path; })[0]; return m ? Object.assign({}, m, { group: "Recent activity" }) : null; }).filter(Boolean);
      var quick = [{ label: "Run query", group: "Quick actions", sub: "Type ! then an SQL condition", action: function () { q.value = "!"; q.focus(); draw(); } },
                   { label: "Add data", group: "Quick actions", sub: "Send data to this project", href: base + "/settings/setup" },
                   { label: "Project settings", group: "Quick actions", sub: "General, keys, delivery, panels", href: base + "/settings/general" },
                   { label: "Light theme", group: "Theme", sub: "Theme", action: function () { setTheme("light"); closeCmd(); } },
                   { label: "Dark theme", group: "Theme", sub: "Theme", action: function () { setTheme("dark"); closeCmd(); } }];
      return live.concat(favs, recent, recentQueries(""), quick);
    }
    var hits = all.filter(function (e) { return (e.label + " " + e.group).toLowerCase().indexOf(needle) >= 0; });
    return recentQueries(needle).concat(hits, rq === raw ? remote : []);
  }
  function draw() {
    list.textContent = ""; items = entries().filter(function (e) { return e.href || e.action; }).concat(entries().filter(function (e) { return !e.href && !e.action; }));
    if (sel >= items.length) sel = 0;
    var last = null;
    items.forEach(function (e, i) {
      if (e.group !== last) { var h = document.createElement("li"); h.className = "cmdk-group"; h.setAttribute("role", "presentation"); h.textContent = e.group; list.appendChild(h); last = e.group; }
      var li = document.createElement("li"), s = document.createElement("span"), g = document.createElement("small");
      s.textContent = e.label; g.textContent = e.sub || ""; li.setAttribute("role", "option"); li.dataset.i = i;
      li.appendChild(s); li.appendChild(g); li.addEventListener("click", function () { go(e); });
      li.addEventListener("mousemove", function (ev) { if (!moved) { if (!ev.movementX && !ev.movementY) return; moved = true; } if (sel !== i) { sel = i; mark(); } }); list.appendChild(li);
    });
    if (!items.length) { var none = document.createElement("li"); none.className = "cmdk-group"; none.textContent = q.value.trim().length < 2 ? "Keep typing to search this project" : "No results"; list.appendChild(none); }
    mark();
  }
  function mark() {
    Array.prototype.forEach.call(list.querySelectorAll("[role=option]"), function (li) { var on = +li.dataset.i === sel; li.setAttribute("aria-selected", on ? "true" : "false"); if (on) li.scrollIntoView({ block: "nearest" }); });
    if (prev) { var e = items[sel]; prev.textContent = ""; if (e) { var t = document.createElement("b"), m = document.createElement("p"), u = document.createElement("code"); t.textContent = e.label; m.textContent = e.group + (e.sub ? " · " + e.sub : ""); u.textContent = e.href || ""; prev.appendChild(t); prev.appendChild(m); if (e.href) prev.appendChild(u); } else prev.textContent = "Highlight a result to preview it"; }
  }
  function go(e) { if (!e) return; if (e.action) { e.action(); return; } if (e.href) { closeCmd(); if (window.olfNavigate) window.olfNavigate(e.href); else location.href = e.href; } }
  function fetchRemote() {
    var v = q.value.trim(); if (!base || v.length < 2 || v.charAt(0) === "!") return;
    fetch(base + "/api/search?q=" + encodeURIComponent(v) + (tok ? "&token=" + tok : ""), { credentials: "same-origin" }).then(function (r) { return r.ok ? r.json() : { items: [] }; })
      .then(function (j) { if (q.value.trim() !== v) return; remote = j.items || []; rq = v; draw(); }).catch(function () { /* the pages still show */ });
  }
  var moved = false;  // the list opens under the pointer: hovering must not change the selection until the mouse really moves
  function place() {  // open from the search box, like Logfire: centred on it, just below the top bar, kept inside the window
    var box = cmd.querySelector(".cmdk-box"), btn = document.getElementById("cmdk-open");
    if (!box || !btn || innerWidth < 820) { if (box) { box.style.marginLeft = ""; } return; }
    var r = btn.getBoundingClientRect(), w = box.offsetWidth, left = Math.max(12, Math.min(innerWidth - w - 12, r.left + r.width / 2 - w / 2));
    box.style.marginLeft = (left - (innerWidth - w) / 2) * 2 + "px";
  }
  function openCmd() { if (!cmd) return; cmd.hidden = false; moved = false; q.value = ""; sel = 0; remote = []; rq = ""; draw(); place(); q.focus(); }
  function closeCmd() { if (cmd) cmd.hidden = true; }
  var ob = document.getElementById("cmdk-open"); if (ob) ob.addEventListener("click", openCmd);
  var tg = document.getElementById("side-toggle"); if (tg) tg.addEventListener("click", toggleSide);
  if (cmd) {
    cmd.addEventListener("mousedown", function (e) { if (e.target === cmd) closeCmd(); });
    q.addEventListener("input", function () { sel = 0; draw(); clearTimeout(timer); timer = setTimeout(fetchRemote, 150); });
    q.addEventListener("keydown", function (e) {
      if (e.key === "ArrowDown") { e.preventDefault(); sel = Math.min(sel + 1, items.length - 1); mark(); }
      else if (e.key === "ArrowUp") { e.preventDefault(); sel = Math.max(sel - 1, 0); mark(); }
      else if (e.key === "Enter" && items[sel]) { e.preventDefault(); go(items[sel]); }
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
    var items = body ? body.rows : document.querySelectorAll(i.getAttribute("data-filter"));  // a table body's rows, or every matching card
    Array.prototype.forEach.call(items || [], function (r) { r.hidden = !!needle && r.textContent.toLowerCase().indexOf(needle) < 0; });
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
/* Sidebar favorites (as in Logfire): star any item to pin it under Live, drag to reorder, "Suggest favorites" picks the pages
   you open most. Kept in this browser; paths are stored relative to the project so they follow you across projects. */
(function () {
  var favs = document.getElementById("favs"); if (!favs) return;
  var base = favs.getAttribute("data-base") || "", tq = favs.getAttribute("data-tq") || "", KEY = "olf.favs", VKEY = "olf.visits";
  var rel = function (href) {  // path below the project, keeping ?tab= style views but never the token
    var u = new URL(href, location.origin), p = u.pathname; u.searchParams.delete("token");
    return p.indexOf(base) === 0 ? (p.slice(base.length) || "/") + (u.searchParams.toString() ? "?" + u.searchParams.toString() : "") : null;
  };
  var load = function (k, d) { try { var v = JSON.parse(localStorage.getItem(k) || "null"); return v == null ? d : v; } catch (e) { return d; } };
  var store = function (k, v) { try { localStorage.setItem(k, JSON.stringify(v)); } catch (e) { /* storage blocked */ } };
  var here = rel(location.pathname); if (here && here !== "/") { var vs = load(VKEY, {}), top = "/" + here.split("/")[1].split("?")[0]; vs[top] = (vs[top] || 0) + 1; store(VKEY, vs); }
  var links = {};  // rel path -> the item in its group
  document.querySelectorAll(".navs .ngrp a.nl").forEach(function (a) { var r = rel(a.getAttribute("href")); if (r && !links[r]) links[r] = a; });
  var list = load(KEY, null) || ["/agents", "/services"];
  function star(a, r) {
    var w = document.createElement("span"); w.className = "nlw"; if (a.parentNode) a.parentNode.insertBefore(w, a); w.appendChild(a);
    var b = document.createElement("button"); b.type = "button"; b.className = "favstar"; b.setAttribute("data-fav", r);
    w.appendChild(b); return b;
  }
  function paint() {
    document.querySelectorAll(".favstar").forEach(function (b) {
      var on = list.indexOf(b.getAttribute("data-fav")) >= 0, name = (b.previousElementSibling.querySelector(".t") || {}).textContent || "";
      b.textContent = on ? "★" : "☆"; b.classList.toggle("on", on); b.setAttribute("aria-pressed", String(on));
      b.setAttribute("aria-label", (on ? "Unfavorite " : "Favorite ") + name); b.title = on ? "Remove from favorites" : "Add to favorites";
    });
  }
  function render() {
    favs.textContent = "";
    list.forEach(function (r, i) {
      var src = links[r]; if (!src) return;
      var a = src.cloneNode(true); a.draggable = true; a.setAttribute("data-fav-i", i);
      a.addEventListener("dragstart", function (e) { e.dataTransfer.setData("text/plain", String(i)); a.classList.add("dragging"); });
      a.addEventListener("dragend", function () { a.classList.remove("dragging"); });
      a.addEventListener("dragover", function (e) { e.preventDefault(); });
      a.addEventListener("drop", function (e) {
        e.preventDefault(); var from = +e.dataTransfer.getData("text/plain"); if (isNaN(from) || from === i) return;
        var item = list.splice(from, 1)[0]; list.splice(i, 0, item); store(KEY, list); render();
      });
      a.addEventListener("keydown", function (e) {  // Alt+Up / Alt+Down reorders from the keyboard
        if (!e.altKey || (e.key !== "ArrowUp" && e.key !== "ArrowDown")) return;
        e.preventDefault(); var j = i + (e.key === "ArrowUp" ? -1 : 1); if (j < 0 || j >= list.length) return;
        list.splice(j, 0, list.splice(i, 1)[0]); store(KEY, list); render(); var n = favs.querySelector('[data-fav-i="' + j + '"]'); if (n) n.focus();
      });
      var b = star(a, r); favs.appendChild(a.parentNode);
      b.addEventListener("click", toggle);
    });
    if (!list.length) {
      var s = document.createElement("button"); s.type = "button"; s.className = "linkbtn favsuggest"; s.textContent = "Suggest favorites";
      s.addEventListener("click", function () {
        var vs = load(VKEY, {}); list = Object.keys(vs).filter(function (k) { return links[k]; }).sort(function (x, y) { return vs[y] - vs[x]; }).slice(0, 3);
        if (!list.length) list = ["/agents", "/services"]; store(KEY, list); render();
      });
      favs.appendChild(s);
    }
    paint();
  }
  function toggle(e) {
    e.preventDefault(); e.stopPropagation();
    var r = e.currentTarget.getAttribute("data-fav"), i = list.indexOf(r);
    if (i >= 0) list.splice(i, 1); else list.push(r);
    store(KEY, list); render();
  }
  Object.keys(links).forEach(function (r) { star(links[r], r).addEventListener("click", toggle); });
  render();
})();
/* What's new: unread count on the top bar button, Mark all as read, Hide notifications (this browser). */
(function () {
  var box = document.getElementById("news"); if (!box) return;
  var K = "olf.news.read", H = "olf.news.hide", badge = document.getElementById("news-n");
  var read = function () { try { return JSON.parse(localStorage.getItem(K) || "[]"); } catch (e) { return []; } };
  var hidden = function () { try { return localStorage.getItem(H) === "1"; } catch (e) { return false; } };
  function paint() {
    var r = read(), n = 0;
    box.querySelectorAll("[data-news]").forEach(function (a) { var u = r.indexOf(a.getAttribute("data-news")) < 0; a.classList.toggle("unread", u); if (u) n++; });
    badge.hidden = !n || hidden(); badge.textContent = n; document.getElementById("news-hide").checked = hidden();
  }
  function mark(ids) { var r = read(); ids.forEach(function (i) { if (r.indexOf(i) < 0) r.push(i); }); try { localStorage.setItem(K, JSON.stringify(r)); } catch (e) { /* ignore */ } paint(); }
  box.querySelectorAll("[data-news]").forEach(function (a) { a.addEventListener("click", function () { mark([a.getAttribute("data-news")]); }); });
  document.getElementById("news-read").addEventListener("click", function () { mark(Array.prototype.map.call(box.querySelectorAll("[data-news]"), function (a) { return a.getAttribute("data-news"); })); });
  document.getElementById("news-hide").addEventListener("change", function (e) { try { localStorage.setItem(H, e.target.checked ? "1" : "0"); } catch (x) { /* ignore */ } paint(); });
  paint();
})();

// In-app navigation without page reloads, like Logfire: tabs, filters and every in-app link fetch the next page and swap only the
// content; the sidebar, top bar and their scroll stay. Live and trace views (they set themselves up on load), another project or
// a page with a different sidebar fall back to a normal load.
(function () {
  var TABS = ".utabs a[href], .tabs a[href], .ptabs a[href], .acttabs a[href], .nbtabs a[href], .seg a[href], [role=tablist] a[href]";
  var SKIP = /\/(logout|login|share\/|static\/|v1\/|oauth\/|api\/)|\.(csv|json|jsonl|md|svg|png|zip)(\?|$)|\/(export|download)\b/;
  function shell(doc) {  // what must stay the same for a content-only swap: body type, sidebar and its links
    var side = doc.querySelector(".side");
    return (doc.body.getAttribute("class") || "").replace(/\b(side-collapsed|nav-open)\b/g, "").trim() + "|" +
      (side ? Array.prototype.map.call(side.querySelectorAll("nav a.nl:not(#favs a)"), function (a) { return a.getAttribute("href"); }).join(",") : "");
  }
  var here = shell(document);
  function syncSide(doc) {  // mark the active sidebar item the way the new page would
    var on = {};
    doc.querySelectorAll(".side a.nl").forEach(function (a) { if (a.classList.contains("on")) on[a.getAttribute("href")] = 1; });
    document.querySelectorAll(".side a.nl").forEach(function (a) {
      var y = !!on[a.getAttribute("href")]; a.classList.toggle("on", y); if (y) a.setAttribute("aria-current", "page"); else a.removeAttribute("aria-current");
    });
  }
  function swap(url, push, page, restore) {
    var box = document.querySelector(".content"); if (!box || document.getElementById("frame")) { location.href = url; return; }
    var y = window.scrollY, sy = box.scrollTop;
    if (push) {  // remember where this page was scrolled, so Back returns there (as a full page load would)
      try { history.replaceState(Object.assign({}, history.state || {}, { olfTab: 1, y: y, sy: sy }), "", location.href); } catch (e) { /* state too big */ }
    }
    document.body.classList.add("olf-loading");
    fetch(url, { credentials: "same-origin" }).then(function (r) {
      if (!r.ok || r.redirected || (r.headers.get("content-type") || "").indexOf("text/html") < 0) throw 0;
      return r.text();
    }).then(function (h) {
      var doc = new DOMParser().parseFromString(h, "text/html"), nc = doc.querySelector(".content");
      if (!nc || nc.querySelector("#frame") || (page && shell(doc) !== here)) throw 0;
      if (push) history.pushState({ olfTab: 1, page: !!page }, "", url);
      document.title = doc.title;
      box.innerHTML = nc.innerHTML;
      box.querySelectorAll("script[src]").forEach(function (old) {  // innerHTML does not run scripts: re-add them
        var s = document.createElement("script"); s.src = old.src; old.replaceWith(s);
      });
      if (page) {
        syncSide(doc); window.scrollTo(0, restore ? restore.y || 0 : 0); box.scrollTop = restore ? restore.sy || 0 : 0; document.body.classList.remove("nav-open");
        if (restore && restore.y) {  // images (logos) load after the swap and grow the page: re-apply until the user scrolls
          var target = restore.y, moved = false, stop = function () { moved = true; };
          ["wheel", "touchstart", "keydown", "mousedown"].forEach(function (ev) { addEventListener(ev, stop, { once: true, passive: true }); });
          [60, 200, 500, 1000].forEach(function (t) { setTimeout(function () { if (!moved && Math.abs(window.scrollY - target) > 2) window.scrollTo(0, target); }, t); });
        }
      }
      else { window.scrollTo(0, y); box.scrollTop = sy; }
      document.body.classList.remove("olf-loading");
    }).catch(function () { location.href = url; });
  }
  window.olfNavigate = function (url) { swap(new URL(url, location.href).href, true, true); };
  document.addEventListener("click", function (e) {
    var a = e.target.closest("a[href]");
    if (!a || e.defaultPrevented || e.button || e.metaKey || e.ctrlKey || e.shiftKey || e.altKey || a.target || a.hasAttribute("download") || a.hasAttribute("data-full")) return;
    var u = new URL(a.href, location.href);
    if (u.origin !== location.origin || SKIP.test(u.pathname)) return;
    if (u.pathname === location.pathname && u.search === location.search && u.hash) return;  // an anchor on this page
    var tab = !!a.closest(TABS);
    e.preventDefault();
    if (a.closest(".side") && a.classList.contains("nl")) {  // highlight the clicked item at once, like Logfire; the swap confirms it
      document.querySelectorAll(".side a.nl.on").forEach(function (x) { x.classList.remove("on"); x.removeAttribute("aria-current"); });
      document.querySelectorAll('.side a.nl[href="' + a.getAttribute("href").replace(/"/g, '\\"') + '"]').forEach(function (x) { x.classList.add("on"); });
    }
    swap(u.href, true, !tab);
  });
  // Filter and time-window forms (GET) refresh the content in place too.
  document.addEventListener("submit", function (e) {
    var f = e.target;
    if (e.defaultPrevented || !f.closest || !f.closest(".content") || (f.method || "get").toLowerCase() !== "get" || f.target) return;
    var u = new URL(f.getAttribute("action") || location.href, location.href);
    if (u.origin !== location.origin) return;
    var fd = new FormData(f); if (e.submitter && e.submitter.name) fd.append(e.submitter.name, e.submitter.value);
    u.search = new URLSearchParams(fd).toString();
    e.preventDefault();
    swap(u.href, true);
  });
  addEventListener("popstate", function (e) { if (e.state && e.state.olfTab) swap(location.href, false, e.state.page, { y: e.state.y, sy: e.state.sy }); });
  if (!history.state) history.replaceState({ olfTab: 1, page: true }, "", location.href);
})();

// Environment picker (sidebar, every page): remembered in a cookie the server reads, so every page filters by it.
(function () {
  var fv = document.getElementById("f-env"); if (!fv) return;
  fv.addEventListener("change", function () {
    document.cookie = "olf_env=" + encodeURIComponent(fv.value) + "; path=/; max-age=" + (fv.value ? 31536000 : 0) + "; samesite=lax";
    if (!document.getElementById("frame")) location.reload();  // Live and trace pages filter in place
  });
})();

// Keep the sidebar's scroll position across page loads (clicking an item low in the list must not jump back to the top).
(function () {
  var side = document.getElementById("side"); if (!side) return;
  var K = "olf.sidescroll";
  try { var y = +sessionStorage.getItem(K); if (y) side.scrollTop = y; } catch (e) { /* storage blocked */ }
  function keep() { try { sessionStorage.setItem(K, String(side.scrollTop)); } catch (e) { /* ignore */ } }
  side.addEventListener("click", function (e) { if (e.target.closest("a")) keep(); });
  addEventListener("pagehide", keep);
})();

// Attribute chips in the span panel (Logfire's ▾): filter Live to this value, exclude it, or copy it.
(function () {
  var open = null;
  function close() { if (open) { open.remove(); open = null; } }
  document.addEventListener("click", function (e) {
    var b = e.target.closest && e.target.closest(".chipmenu");
    if (!b) { if (open && !e.target.closest(".chipmenu-list")) close(); return; }
    e.preventDefault(); e.stopPropagation();
    if (open) { close(); return; }
    var chip = b.closest("[data-col]"), col = chip.getAttribute("data-col"), val = chip.getAttribute("data-val");
    var lit = chip.hasAttribute("data-num") ? val : "'" + val.replace(/'/g, "''") + "'";
    var base = location.pathname.split("/traces/")[0].replace(/\/$/, "") + "/";
    var win = new URLSearchParams(location.search).get("window");
    var go = function (cond) { location.href = base + "?all=1&sql=" + encodeURIComponent(cond) + (win ? "&window=" + encodeURIComponent(win) : ""); };
    var m = document.createElement("div"); m.className = "menu chipmenu-list"; m.setAttribute("role", "menu");
    [["Filter to this value", function () { go(col + " = " + lit); }], ["Exclude this value", function () { go(col + " != " + lit); }],
     ["Copy value", function () { if (navigator.clipboard) navigator.clipboard.writeText(val); close(); }]].forEach(function (it) {
      var x = document.createElement("button"); x.type = "button"; x.setAttribute("role", "menuitem"); x.textContent = it[0];
      x.addEventListener("click", it[1]); m.appendChild(x);
    });
    var r = b.getBoundingClientRect();
    m.style.position = "fixed"; m.style.top = (r.bottom + 4) + "px"; m.style.left = Math.max(8, r.right - 180) + "px"; m.style.zIndex = 60;
    document.body.appendChild(m); open = m; m.querySelector("button").focus();
  });
  document.addEventListener("keydown", function (e) { if (e.key === "Escape") close(); });
})();
