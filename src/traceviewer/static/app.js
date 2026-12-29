// Live view: collapsed trace list, search/range/filter, histogram, details panel (resizable), polling. No framework.
(function () {
  var $ = function (id) { return document.getElementById(id); };
  var frame = $("frame"), views = $("views");
  if (!frame) return;
  var shift = 0;  // ms the window is moved back from now by the timeline arrows (0 = up to now)
  var env = "", open = {}, selected = null, query = "", showAll = /[?&]all=1/.test(location.search), errOnly = false, svc = "", range = 0, live = true;
  var q = $("q"), tree = function () { return $("tree"); };
  var expandAll = function () { return !!tree().hasAttribute("data-expand"); };
  var win = null, view = null; // win: [from, to] ms picked by dragging on the chart; view: the chart's own extent
  var rangeEl = $("range");
  if (rangeEl) { range = +rangeEl.dataset.default || 0; rangeEl.value = String(range); }

  function rows() { return tree().querySelectorAll(".row"); }
  var pad = function (n, w) { return String(n).padStart(w || 2, "0"); };
  // Times in the viewer's zone (theme.js: the browser's, or UTC if picked), like the server-rendered rows
  var TZF = (function () { try { return new Intl.DateTimeFormat("en-GB", { timeZone: window.olfTimeZone || "UTC", hourCycle: "h23", month: "short", day: "2-digit", hour: "2-digit", minute: "2-digit", second: "2-digit" }); } catch (e) { return new Intl.DateTimeFormat("en-GB", { timeZone: "UTC", hourCycle: "h23", month: "short", day: "2-digit", hour: "2-digit", minute: "2-digit", second: "2-digit" }); } })();
  var tparts = function (ms) { var o = {}; TZF.formatToParts(new Date(ms)).forEach(function (p) { o[p.type] = p.value; }); return o; };
  var hms = function (ms) { var p = tparts(ms); return p.hour + ":" + p.minute + ":" + p.second; };

  // Group-level filters (range, service, errors); row-level: search, collapse, noise.
  function layout() {
    var t = tree(), now = Date.now() - shift, cut = range ? now - range * 1000 : 0, hide = {};
    var shown = 0, total = 0;
    t.querySelectorAll(".grp").forEach(function (g) {
      var inRange = (!cut || +g.dataset.ts >= cut) && (!shift || +g.dataset.ts <= now) && (!svc || g.dataset.svcs.split("|").indexOf(svc) >= 0) && (!env || g.dataset.envs.split("|").indexOf(env) >= 0) && (!errOnly || +g.dataset.errors > 0);
      var ok = inRange && (!win || (+g.dataset.ts >= win[0] && +g.dataset.ts <= win[1]));
      g.classList.toggle("out", !inRange);  // the chart still counts groups that only the brush selection hides
      g.classList.toggle("wout", inRange && !ok);
      var any = false;
      g.querySelectorAll(".row").forEach(function (r) {
        var id = r.dataset.id, p = r.dataset.parent;
        hide[id] = !!p && (hide[p] || !(open[p] || (expandAll() && open[p] !== false)));
        r.classList.toggle("hidden", !query && hide[id]);
        r.classList.toggle("nomatch", !!query && r.textContent.toLowerCase().indexOf(query) < 0);
        r.classList.toggle("selected", id === selected);
        var b = r.querySelector("button.box");
        if (b) { var o = !!(open[id] || (expandAll() && open[id] !== false)); b.setAttribute("aria-expanded", String(o)); b.textContent = (o ? "-" : "+") + b.dataset.n; if (o) any = true; }
      });
      g.classList.toggle("open", any || (expandAll() && g.querySelector(".box") === null));
      if (ok) { shown++; total += g.querySelectorAll(".row").length; }
    });
    var st = $("status");
    if (st) {
      var lbl = LABELS[range];
      st.textContent = (shift && range ? "Showing records from " + clock(cut) + " to " + clock(now) : range ? "Showing records from the last " + lbl : "Showing all records") + " · " + shown + " trace" + (shown === 1 ? "" : "s") + ", " + total + " spans";
    }
    histogram(cut, now);
    nodata(shown, cut, now);
  }
  var LABELS = { 300: "5 minutes", 900: "15 minutes", 1800: "30 minutes", 3600: "hour", 21600: "6 hours", 86400: "24 hours", 604800: "7 days", 2592000: "30 days" };
  function clock(ms) { return hms(ms); }
  // Logfire's empty state: say which window is empty and offer the next wider ones.
  function nodata(shown, cut, now) {
    var box = $("nodata"); if (!box) return;
    var wider = [900, 1800, 3600].filter(function (r) { return range && r > range; });
    box.hidden = !(range && !shown);
    if (box.hidden) return;
    box.textContent = "";
    var p = document.createElement("p"); p.textContent = "No records from " + clock(cut) + " to " + clock(now) + " (last " + (LABELS[range] || "period") + ")."; box.appendChild(p);
    if (!wider.length) return;
    var l = document.createElement("p"); l.className = "muted"; l.textContent = "Expand to"; box.appendChild(l);
    var row = document.createElement("div"); row.className = "nodata-btns";
    wider.forEach(function (r) {
      var b = document.createElement("button"); b.type = "button"; b.textContent = "Last " + (LABELS[r] === "hour" ? "hour" : LABELS[r]);
      b.addEventListener("click", function () { range = r; rangeEl.value = String(r); win = null; layout(); save(); });
      row.appendChild(b);
    });
    box.appendChild(row);
  }

  // Logfire's timeline: every record in the window counted by the server (not just the traces on screen), ~120 bars
  // sitting on fixed clock boundaries so the strip slides with time, empty buckets as grey dashes, ticks at round times.
  var tl = { key: "", map: null, at: 0, busy: false };
  var MON = ["Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"];
  var STEPS = [6e4, 12e4, 3e5, 6e5, 9e5, 18e5, 36e5, 72e5, 108e5, 216e5, 432e5, 864e5, 1728e5, 6048e5];
  var urlSql = new URLSearchParams(location.search).get("sql") || "", urlTok = new URLSearchParams(location.search).get("token") || "";
  function dur(ms) { var m = Math.round(ms / 6e4); return m < 60 ? m + "m" : m < 1440 ? Math.round(m / 60) + "h" : Math.round(m / 1440) + "d"; }
  function fetchCounts(lo, hi, w, key) {
    if (tl.busy) return; tl.busy = true;
    var u = location.pathname.replace(/\/$/, "") + "/api/timeline?lo=" + Math.floor(lo - w) + "&hi=" + Math.ceil(hi + w) + "&w=" + w + (urlSql ? "&sql=" + encodeURIComponent(urlSql) : "") + (urlTok ? "&token=" + encodeURIComponent(urlTok) : "");
    fetch(u, { credentials: "same-origin" }).then(function (r) { return r.ok ? r.json() : null; }).then(function (d) {
      tl.busy = false; tl.at = Date.now();
      if (!d) return;
      var m = {}; d.b.forEach(function (x) { m[x[0]] = x; }); tl.map = m; tl.key = key; redraw();
    }).catch(function () { tl.busy = false; tl.at = Date.now(); });
  }
  var lastCut = 0, lastUpper = 0;
  function redraw() { histogram(lastCut, lastUpper); }
  function histogram(cut, upper) {
    var svgEl = $("hist-svg"); if (!svgEl) return;
    lastCut = cut; lastUpper = upper;
    var now = upper || Date.now(), lo = cut, hi = now, local = {};
    var rowsTs = [];
    tree().querySelectorAll(".grp:not(.out) .row").forEach(function (r) { rowsTs.push([+r.dataset.ts, r.dataset.error === "true"]); });
    if (!cut) { lo = rowsTs.reduce(function (m, p) { return Math.min(m, p[0]); }, now - 36e5); }
    if (hi - lo < 6e4) hi = lo + 6e4;
    view = { lo: lo, hi: hi }; drawBrush();
    var N = 120, w = Math.max(1000, Math.round((hi - lo) / N / 1000) * 1000);
    var key = w + "|" + urlSql + "|" + (cut ? "r" : "a");
    if (key !== tl.key || Date.now() - tl.at > 5000) fetchCounts(lo, hi, w, key);
    var server = tl.key === key ? tl.map : null;
    if (!server) rowsTs.forEach(function (p) { var k = Math.floor(p[0] / w), x = local[k] || (local[k] = [k, 0, 0]); x[1]++; if (p[1]) x[2]++; });
    var src = server || local, b0 = Math.floor(lo / w), b1 = Math.floor(hi / w), max = 1, k;
    for (k = b0; k <= b1; k++) if (src[k]) max = Math.max(max, src[k][1]);
    var span = hi - lo, bw = 1000 * w / span, out = "";
    for (k = b0; k <= b1; k++) {
      var x = 1000 * (k * w - lo) / span, c = src[k], n = c ? c[1] : 0;
      if (x + bw < 0 || x > 1000) continue;
      if (!n) { out += '<rect class="hb z" x="' + (x + bw * 0.15).toFixed(1) + '" y="54.5" width="' + (bw * 0.7).toFixed(1) + '" height="1.5"/>'; continue; }
      var h = Math.max(2, 52 * n / max), eh = c[2] ? Math.max(2, 52 * c[2] / max) : 0;
      out += '<rect class="hb" x="' + (x + bw * 0.1).toFixed(1) + '" y="' + (56 - h).toFixed(1) + '" width="' + (bw * 0.8).toFixed(1) + '" height="' + h.toFixed(1) + '"/>';
      if (eh) out += '<rect class="hb e" x="' + (x + bw * 0.1).toFixed(1) + '" y="' + (56 - eh).toFixed(1) + '" width="' + (bw * 0.8).toFixed(1) + '" height="' + eh.toFixed(1) + '"/>';
    }
    svgEl.innerHTML = out; $("hist-max").textContent = max;
    var hm = function (ms) { return hms(ms).slice(0, 5); };
    var day = function (ms) { var p = tparts(ms); return p.month + " " + p.day; };
    var edge = function (ms) { return span > 2 * 864e5 ? day(ms) + ", " + hm(ms) : hm(ms); };
    var step = STEPS.filter(function (st) { return span / st <= 7; })[0] || STEPS[STEPS.length - 1];
    var ax = '<span style="left:0">' + edge(lo) + '</span><span style="left:100%;transform:translateX(-100%)">' + edge(hi) + "</span>";
    for (var t = Math.ceil(lo / step) * step; t < hi; t += step) {
      var f = (t - lo) / span; if (f < 0.06 || f > 0.94) continue;
      ax += '<span style="left:' + (100 * f).toFixed(2) + '%;transform:translateX(-50%)">' + (step >= 864e5 ? day(t) : hm(t)) + "</span>";
    }
    $("hist-x").innerHTML = ax;
    var nowEl = $("hist-now"); if (nowEl) nowEl.hidden = !!shift || !cut;
    if (brush) brush.setAttribute("data-label", win ? dur(win[1] - win[0]) : dur(span));
    var tot = $("total"); if (tot) tot.textContent = rangeEl ? rangeEl.options[rangeEl.selectedIndex].text.replace("Last ", "").replace(/^hour$/, "1 hour") : "";
  }
  // The strip moves with the clock while Live is on: redraw every second, re-filter the list every 10.
  var tick = 0;
  setInterval(function () {
    if (!live || shift || !range || document.hidden) return;
    if (++tick % 10 === 0) layout(); else histogram(Date.now() - range * 1000, Date.now());
  }, 1000);

  // Drag on the chart to pick a window (Logfire's timeline brush); a plain click clears it. Zoom steps through the range list.
  var hist = $("hist"), brush = $("brush"), hsvg = $("hist-svg");
  function geom() {  // where the chart really is, so the selection lines up whatever the padding
    var s = hsvg.getBoundingClientRect(), h = hist.getBoundingClientRect();
    return { left: s.left, w: s.width, offL: s.left - h.left, offT: s.top - h.top, h: s.height };
  }
  function drawBrush() {
    if (!brush || !view || !hsvg) return;
    var g = geom(), span = (view.hi - view.lo) || 1, w = win || [view.lo, view.hi];
    var l = Math.max(0, (w[0] - view.lo) / span), r = Math.min(1, (w[1] - view.lo) / span);
    brush.hidden = false; brush.classList.toggle("full", !win);
    brush.style.left = (g.offL + l * g.w) + "px"; brush.style.width = Math.max(0, (r - l) * g.w) + "px"; brush.style.top = g.offT + "px"; brush.style.height = g.h + "px";
  }
  function pick(a, b) { win = Math.abs(b - a) < 0.01 ? null : [Math.min(a, b), Math.max(a, b)]; layout(); save(); }
  if (hist) hist.addEventListener("mousedown", function (e) {
    if (!view || e.button) return;
    var g = geom(), x0 = g.left, w = g.w;
    var at = function (cx) { return Math.min(1, Math.max(0, (cx - x0) / w)); }, a = at(e.clientX), b = a;
    var frac = function (f) { return view.lo + f * (view.hi - view.lo); };
    e.preventDefault();
    var move = function (m) { b = at(m.clientX); win = [frac(Math.min(a, b)), frac(Math.max(a, b))]; drawBrush(); };
    var up = function () { document.removeEventListener("mousemove", move); document.removeEventListener("mouseup", up); pick(frac(a), frac(b)); };
    document.addEventListener("mousemove", move); document.addEventListener("mouseup", up);
  });
  // Grips on both ends of the selection (the whole range until you pick one): drag to move that edge.
  if (brush) ["l", "r"].forEach(function (side) {
    var el = document.createElement("span"); el.className = "grip " + side; el.setAttribute("aria-hidden", "true"); brush.appendChild(el);
    el.addEventListener("mousedown", function (e) {
      if (!view || e.button) return; e.preventDefault(); e.stopPropagation();
      var g = geom(), start = win ? win.slice() : [view.lo, view.hi], full = view.hi - view.lo;
      var at = function (cx) { return view.lo + Math.min(1, Math.max(0, (cx - g.left) / g.w)) * full; };
      var move = function (m) { var v = at(m.clientX); win = side === "l" ? [Math.min(v, start[1]), start[1]] : [start[0], Math.max(v, start[0])]; drawBrush(); };
      var up = function () { document.removeEventListener("mousemove", move); document.removeEventListener("mouseup", up); if (win && win[1] - win[0] >= full * 0.99) win = null; layout(); save(); };
      document.addEventListener("mousemove", move); document.addEventListener("mouseup", up);
    });
  });
  function stepRange(d) {
    if (!rangeEl) return;
    var i = Math.min(rangeEl.options.length - 1, Math.max(0, rangeEl.selectedIndex + d));
    win = null; rangeEl.selectedIndex = i; range = +rangeEl.value; layout(); save();
  }
  [["zin", -1], ["zout", 1]].forEach(function (p) { var b = $(p[0]); if (b) b.addEventListener("click", function () { stepRange(p[1]); }); });
  // Shift the window back and forward by its own length (Logfire's timeline arrows). Going back pauses Live and asks the server
  // for a longer list when the loaded traces do not reach that far.
  var tb = $("t-back"), tf = $("t-fwd");
  function setShift(ms) {
    shift = Math.max(0, ms);
    if (tf) tf.disabled = !shift;
    var lvb = $("live");
    if (shift && live && lvb) { live = false; lvb.setAttribute("aria-pressed", "false"); $("live-t").textContent = "Paused"; }
    if (!shift && !live && lvb) { live = true; lvb.setAttribute("aria-pressed", "true"); $("live-t").textContent = "Live"; }
  }
  if (tb) tb.addEventListener("click", function () {
    if (!range) return;
    setShift(shift + range * 1000); win = null; layout();
    var oldest = Infinity; tree().querySelectorAll(".grp").forEach(function (g) { oldest = Math.min(oldest, +g.dataset.ts); });
    older = 10; loadOlder();
  });
  var older = 0;  // how many more "Load more" rounds a shift back may still ask for
  function loadOlder() {
    var oldest = Infinity; tree().querySelectorAll(".grp").forEach(function (g) { oldest = Math.min(oldest, +g.dataset.ts); });
    var more = tree().querySelector("[data-more]");
    if (older > 0 && more && oldest > Date.now() - shift - range * 1000) { older--; more.click(); } else older = 0;
  }
  if (tf) tf.addEventListener("click", function () { setShift(shift - range * 1000); win = null; layout(); });
  var zr = $("zreset"); if (zr) zr.addEventListener("click", function () { win = null; setShift(0); if (rangeEl) { range = +rangeEl.dataset.default || 0; rangeEl.value = String(range); } layout(); save(); });

  layout();
  var host = views.closest(".center"); host.scrollTop = host.scrollHeight;
  // Plain text filters the rows as you type; something that reads as an SQL condition is applied on Enter, by the server (?sql=).
  var SQLISH = /[=<>!]|\b(like|is|in|and|or|not|between)\b/i;
  if (q) q.addEventListener("input", function () { query = SQLISH.test(q.value) ? "" : q.value.trim().toLowerCase(); layout(); });
  function runFilter() {
    var v = q.value.trim(), u = new URL(location.href);
    if (SQLISH.test(v)) u.searchParams.set("sql", v); else if (u.searchParams.has("sql") && !v) u.searchParams.delete("sql"); else return false;
    location.href = u.href; return true;
  }
  if (q) q.addEventListener("keydown", function (e) { if (e.key === "Enter" && !e.shiftKey && runFilter()) e.preventDefault(); });
  // The filter panel (Logfire's "Write a filter"): the search pill opens it; Examples, Add filter chips, Quick / Recent / Saved.
  var fpanel = $("fpanel"), sbtn = $("searchbtn");
  function setSearch(on) {
    if (!fpanel) return;
    fpanel.hidden = !on; sbtn.setAttribute("aria-expanded", String(on));
    $("searchbtn-t").textContent = on ? "Close Search" : (new URL(location.href).searchParams.get("sql") || "Search & filter with SQL...");
    $("searchbtn-k").textContent = on ? "Esc" : "/";
    if (on) { q.focus(); q.setSelectionRange(q.value.length, q.value.length); }
    try { sessionStorage.setItem("olf.fpanel", on ? "1" : "0"); } catch (e) { /* ignore */ }
  }
  if (sbtn) sbtn.addEventListener("click", function () { setSearch(fpanel.hidden); });
  if (fpanel) {
    var addCond = function (c) { var v = q.value.trim(); q.value = v ? v + " and " + c : c; q.dispatchEvent(new Event("input", { bubbles: true })); q.focus(); };
    $("fp-close").addEventListener("click", function () { setSearch(false); });
    $("fp-run").addEventListener("click", function () { if (!runFilter()) q.focus(); });
    $("fp-ex").addEventListener("click", function () { var ex = $("fp-examples"); ex.hidden = !ex.hidden; this.setAttribute("aria-expanded", String(!ex.hidden)); });
    fpanel.addEventListener("click", function (e) {
      var b = e.target.closest("[data-sql]"); if (b && !b.closest(".fp-tabs")) { q.value = b.getAttribute("data-sql"); runFilter(); return; }
      var a = e.target.closest("[data-add]"); if (a) { addCond(a.getAttribute("data-add")); var d = a.closest("details"); if (d) d.open = false; return; }
      var t = e.target.closest(".fp-tabs [data-tab]");
      if (t) {
        fpanel.querySelectorAll(".fp-tabs [data-tab]").forEach(function (x) { x.setAttribute("aria-selected", String(x === t)); });
        fpanel.querySelectorAll(".fp-list").forEach(function (l) { l.hidden = l.getAttribute("data-tab") !== t.getAttribute("data-tab"); });
      }
    });
    var open0 = false; try { open0 = sessionStorage.getItem("olf.fpanel") === "1"; } catch (e) { /* ignore */ }
    if (open0 || /[?&]sql=/.test(location.search) && document.querySelector(".sqlnote.err")) setSearch(true);
  }
  if (rangeEl) rangeEl.addEventListener("change", function () { range = +rangeEl.value; layout(); });
  var fs = $("f-svc"), fe = $("f-err"), fa = $("f-all"), mode = $("mode");
  if (mode) mode.addEventListener("click", function (e) {
    var b = e.target.closest("button"); if (!b) return;
    showAll = b.dataset.all === "1";
    mode.querySelectorAll("button").forEach(function (x) { x.setAttribute("aria-pressed", String(x === b)); });
    var u = new URL(location.href); if (showAll) u.searchParams.set("all", "1"); else u.searchParams.delete("all");
    history.replaceState(null, "", u.href); refresh();
  });
  var fv = $("f-env");  // Environment selector in the sidebar; remembered in this browser
  if (fv) {  // the picked environment comes from the server (cookie olf_env, set by common.js); Live filters in place
    if (fv.value) { env = fv.value; layout(); }
    fv.addEventListener("change", function () { env = fv.value; layout(); });
  }
  if (fs) fs.addEventListener("change", function () { svc = fs.value; layout(); });
  if (fe) fe.addEventListener("change", function () { errOnly = fe.checked; layout(); });
  if (fa) { fa.checked = showAll; fa.addEventListener("change", function () { showAll = fa.checked; refresh(); }); }
  var col = $("collapse"); if (col) col.addEventListener("click", function () { open = {}; rows().forEach(function (r) { open[r.dataset.id] = false; }); layout(); });
  var lv = $("live"); if (lv) lv.addEventListener("click", function () { live = !live; lv.setAttribute("aria-pressed", String(live)); $("live-t").textContent = live ? "Live" : "Paused"; });
  var ex = $("expand"); if (ex) ex.addEventListener("click", function () { rows().forEach(function (r) { open[r.dataset.id] = true; }); layout(); });
  var cl = $("clear"); if (cl) cl.addEventListener("click", function () {
    var q = $("q"); if (q) { q.value = ""; q.dispatchEvent(new Event("input", { bubbles: true })); }
    var cu = new URL(location.href); if (cu.searchParams.has("sql")) { cu.searchParams.delete("sql"); location.href = cu.href; return; }
    var sv = $("f-svc"); if (sv) { sv.value = ""; sv.dispatchEvent(new Event("change", { bubbles: true })); }
    var er = $("f-err"); if (er && er.checked) { er.checked = false; er.dispatchEvent(new Event("change", { bubbles: true })); }
  });
  // Keep the toolbar between pages (per project): range, search text, service, errors-only, paused. An ?sql= filter lives in the URL, not here.
  var SK = "olf.live:" + location.pathname.replace(/\/$/, ""), hasSql = /[?&](sql|window)=/.test(location.search);  // a link's own query or range beats the remembered one
  function save() { try { localStorage.setItem(SK, JSON.stringify({ range: range, q: q ? q.value : "", svc: svc, err: errOnly, live: live })); } catch (e) { /* storage may be blocked */ } }
  try {
    var st = JSON.parse(localStorage.getItem(SK) || "null");
    if (st) {
      if (rangeEl && !hasSql && rangeEl.querySelector('option[value="' + st.range + '"]')) { range = +st.range; rangeEl.value = String(range); }
      if (q && !q.value && st.q && !SQLISH.test(st.q)) { q.value = st.q; query = st.q.trim().toLowerCase(); }
      if (fs && st.svc && fs.querySelector('option[value="' + String(st.svc).replace(/"/g, '\\"') + '"]')) { svc = st.svc; fs.value = svc; }
      if (fe && st.err) { errOnly = true; fe.checked = true; }
      if (lv && st.live === false) { live = false; lv.setAttribute("aria-pressed", "false"); $("live-t").textContent = "Paused"; }
      layout();
    }
  } catch (e) { /* ignore a bad saved value */ }
  [[rangeEl, "change"], [q, "input"], [fs, "change"], [fe, "change"], [lv, "click"]].forEach(function (p) { if (p[0]) p[0].addEventListener(p[1], save); });
  addEventListener("keydown", function (e) {
    if (e.key === "/" && q && !/^(INPUT|SELECT|TEXTAREA)$/.test(document.activeElement.tagName)) { e.preventDefault(); if (fpanel) setSearch(true); else q.focus(); }
    if (e.key === "Escape") { if (fpanel && !fpanel.hidden) { setSearch(false); return; } if (document.activeElement === q) q.blur(); setOpen(false); }
  });

  var panel = $("panel"), pane = $("pane"), handle = $("handle"), KEY = "tv.panelW", MIN = 300, token = 0;
  var clamp = function (w) { return Math.max(MIN, Math.min(w, innerWidth * 0.7)); };
  var saved = null;
  try { saved = parseFloat(localStorage.getItem(KEY)); } catch (e) {}
  var width = clamp(saved > 0 ? saved : innerWidth * 0.45);
  var apply = function () { frame.style.setProperty("--panel-w", width + "px"); };
  apply();
  addEventListener("resize", function () { width = clamp(width); apply(); });
  try { if (localStorage.getItem("olf.dock") === "bottom") frame.setAttribute("data-dock", "bottom"); } catch (x) {}
  function setOpen(o) {
    if (o === frame.hasAttribute("data-open")) return;
    frame.classList.add("animating");
    frame.toggleAttribute("data-open", o);
    setTimeout(function () { frame.classList.remove("animating"); }, 250);
    if (!o) { selected = null; layout(); saveView(); }
  }
  // This tab's view, as Logfire keeps it: expanded rows, the selected span and where the list was scrolled survive a reload
  // or coming back to Live. Per tab (sessionStorage), so two tabs do not fight.
  var VK = SK + ":view", viewHost = views.closest(".center"), viewTimer = 0, keepScroll = false, keepTop = null;
  ["wheel", "touchstart", "keydown"].forEach(function (ev) { addEventListener(ev, function () { keepScroll = false; }, { passive: true }); });
  function saveView() {
    try {
      var keep = {}, n = 0;
      Object.keys(open).forEach(function (k) { if (n < 500) { keep[k] = open[k]; n++; } });
      sessionStorage.setItem(VK, JSON.stringify({ open: keep, sel: selected, top: viewHost ? viewHost.scrollTop : 0 }));
    } catch (e) { /* storage may be blocked */ }
  }
  if (viewHost) viewHost.addEventListener("scroll", function () { clearTimeout(viewTimer); viewTimer = setTimeout(saveView, 200); }, { passive: true });
  function load(id, url) {
    var my = ++token;
    selected = id; layout(); saveView();
    pane.innerHTML = '<div class="empty">Loading...</div>';
    setOpen(true);
    fetch(url).then(function (r) { if (!r.ok) throw 0; return r.text(); })
      .then(function (h) { if (my === token) pane.innerHTML = h; })
      .catch(function () { if (my === token) pane.innerHTML = '<div class="empty">Could not load span.</div>'; });
  }
  function show(row) { var a = row.querySelector("a.spanlink"); if (a) load(row.dataset.id, a.dataset.fragment); }
  views.addEventListener("click", function (e) {
    var tg = e.target.closest("button.box");
    if (tg) { var id = tg.closest(".row").dataset.id; open[id] = tg.getAttribute("aria-expanded") !== "true"; layout(); saveView(); return; }
    var row = e.target.closest(".row");
    if (!row || !row.querySelector("a.spanlink") || e.metaKey || e.ctrlKey || e.shiftKey || e.button) return; // keep open-in-new-tab working
    e.preventDefault(); show(row);
  });
  // Panel: close, copy, tabs, Pretty|JSON (delegated: the fragment is swapped per span).
  pane.addEventListener("click", function (e) {
    var lk = e.target.closest("a[data-sel]");
    if (lk) { e.preventDefault(); load(lk.dataset.sel, lk.dataset.fragment); return; }
    var b = e.target.closest("button"); if (!b) return;
    if (b.dataset.act === "close") return setOpen(false);
    if (b.dataset.act === "dock") {
      var bottom = frame.getAttribute("data-dock") !== "bottom";
      frame.toggleAttribute("data-dock", false); if (bottom) frame.setAttribute("data-dock", "bottom");
      try { localStorage.setItem("olf.dock", bottom ? "bottom" : ""); } catch (x) {}
      b.setAttribute("aria-pressed", String(bottom)); return;
    }
    if (b.dataset.act === "dataset") { var box = pane.querySelector(".dsbox"); if (box) box.hidden = !box.hidden; return; }
    if (b.dataset.copy != null) {
      var v = b.dataset.copy; if (v.charAt(0) === "/") v = location.origin + v;
      try { navigator.clipboard.writeText(v); } catch (x) {}
      var old = b.title; b.title = "Copied"; setTimeout(function () { b.title = old; }, 1200); return;
    }
    if (b.dataset.tab) {
      pane.querySelectorAll(".tabs button").forEach(function (t) { t.setAttribute("aria-selected", String(t === b)); });
      pane.querySelectorAll(".tabp").forEach(function (p) { p.hidden = p.dataset.pane !== b.dataset.tab; });
    }
    if (b.dataset.view) {
      var mine = [].map.call(b.parentNode.querySelectorAll("button"), function (t) { return t.dataset.view; });
      b.parentNode.querySelectorAll("button").forEach(function (t) { t.setAttribute("aria-pressed", String(t === b)); });
      pane.querySelectorAll(".view").forEach(function (p) { if (mine.indexOf(p.dataset.viewpane) >= 0) p.hidden = p.dataset.viewpane !== b.dataset.view; });
    }
  });
  // Raw Data search: hide JSON lines whose text lacks the query; a line holding a match keeps its ancestors.
  pane.addEventListener("input", function (e) {
    if (!e.target.classList.contains("rawq")) return;
    var v = e.target.value.trim().toLowerCase(), root = e.target.parentNode;
    root.querySelectorAll("details.jt").forEach(function (d) { if (v) d.open = true; });
    root.querySelectorAll(".jl").forEach(function (l) { l.hidden = !!v && l.textContent.toLowerCase().indexOf(v) < 0; });
  });
  var drag = null, raf = 0;
  handle.addEventListener("pointerdown", function (e) { drag = { x: e.clientX, w: width }; handle.setPointerCapture(e.pointerId); frame.classList.add("dragging"); });
  handle.addEventListener("pointermove", function (e) {
    if (!drag) return;
    var x = e.clientX; cancelAnimationFrame(raf);
    raf = requestAnimationFrame(function () { width = clamp(drag.w - (x - drag.x)); apply(); });
  });
  function end() { if (!drag) return; drag = null; frame.classList.remove("dragging"); try { localStorage.setItem(KEY, String(width)); } catch (e) {} }
  handle.addEventListener("pointerup", end); handle.addEventListener("pointercancel", end);

  var au = tree().getAttribute("data-auto"), arow = au && tree().querySelector('.row[data-id="' + au + '"]');
  if (arow) show(arow); // one agent run in this trace: open its chat straight away
  // Swap the list in place so collapse state, filters, selection and scroll survive. showAll rides on ?all=1.
  var busy = false;
  document.addEventListener("click", function (e) {  // "Load N more": ask for a longer list; polling keeps using the same length
    var b = e.target.closest && e.target.closest("[data-more]"); if (!b) return;
    var u = new URL(location.href); u.searchParams.set("n", b.dataset.more); history.replaceState(null, "", u.href); b.disabled = true; refresh();
  });
  function refresh() {
    if (busy) return; busy = true;
    var u = new URL(location.href); if (showAll) u.searchParams.set("all", "1"); else u.searchParams.delete("all");
    fetch(u.href, { cache: "no-store" }).then(function (r) { return r.ok ? r.text() : Promise.reject(); }).then(function (h) {
      var nt = new DOMParser().parseFromString(h, "text/html").getElementById("tree"), cur = tree();
      if (!nt || nt.innerHTML === cur.innerHTML) return;
      var atEnd = host.scrollHeight - host.scrollTop - host.clientHeight < 40;
      cur.innerHTML = nt.innerHTML; layout();
      if (atEnd && !keepScroll) host.scrollTop = host.scrollHeight;
      else if (keepScroll && keepTop !== null) host.scrollTop = keepTop;  // a restored view stays where it was put back
      if (older) setTimeout(loadOlder, 0);
    }).catch(function () {}).then(function () { busy = false; });
  }

  var nb = $("to-newest");
  if (nb) {
    var near = function () { return host.scrollHeight - host.scrollTop - host.clientHeight < 80; };
    host.addEventListener("scroll", function () { nb.hidden = near(); }, { passive: true });
    nb.addEventListener("click", function () { host.scrollTo({ top: host.scrollHeight, behavior: "smooth" }); });
  }
  // AI wand: a Gateway model turns the plain English in the filter box into the SQL condition, then runs it.
  var ai = $("fp-ai"), note = $("agentcmd-note");
  if (ai) ai.addEventListener("click", function () {
    var v = q.value.trim(); if (!v) { q.placeholder = "Describe what you want to see, then press the wand"; q.focus(); return; }
    note.hidden = false; note.className = "cmdnote muted small"; note.textContent = "Writing the filter..."; ai.disabled = true;
    fetch(ai.getAttribute("data-api"), { method: "POST", credentials: "same-origin", headers: { "content-type": "application/json" }, body: JSON.stringify({ command: v }) })
      .then(function (r) { return r.json().then(function (j) { return { ok: r.ok, j: j }; }); })
      .then(function (x) {
        ai.disabled = false;
        if (!x.ok) { note.className = "cmdnote err small"; note.textContent = x.j.detail || "The filter could not be written."; return; }
        q.value = x.j.sql; runFilter();
      }).catch(function () { ai.disabled = false; note.className = "cmdnote err small"; note.textContent = "The model could not be reached."; });
  });
  // Filter history: every applied SQL filter, newest first, in this browser. Go back returns to the one before.
  var HK = "olf.livehist:" + location.pathname.replace(/\/$/, ""), cur = new URL(location.href).searchParams.get("sql") || "", fhist = [];
  try { fhist = JSON.parse(localStorage.getItem(HK) || "[]"); } catch (e) { fhist = []; }
  if (cur && fhist[0] !== cur) { fhist = [cur].concat(fhist.filter(function (x) { return x !== cur; })).slice(0, 20); try { localStorage.setItem(HK, JSON.stringify(fhist)); } catch (e) { /* ignore */ } }
  var hb = $("h-back"), hl = $("h-list");
  function go(sql) { var u = new URL(location.href); if (sql) u.searchParams.set("sql", sql); else u.searchParams.delete("sql"); location.href = u.href; }
  if (hb) {
    hb.disabled = !cur;
    hb.addEventListener("click", function () { var i = fhist.indexOf(cur); go(i >= 0 && fhist[i + 1] ? fhist[i + 1] : ""); });
  }
  if (hl && fhist.length) {
    hl.textContent = "";
    fhist.forEach(function (h) { var b = document.createElement("button"); b.type = "button"; b.className = "linkbtn histitem" + (h === cur ? " on" : ""); b.textContent = h; b.title = h; b.addEventListener("click", function () { go(h); }); hl.appendChild(b); });
    var clr = document.createElement("button"); clr.type = "button"; clr.className = "linkbtn small muted"; clr.textContent = "Clear history";
    clr.addEventListener("click", function () { try { localStorage.removeItem(HK); } catch (e) { /* ignore */ } hl.textContent = ""; });
    hl.appendChild(clr);
  }
  var rec = $("fp-recent");
  if (rec && fhist.length) {
    rec.textContent = "";
    fhist.forEach(function (h) { var b = document.createElement("button"); b.type = "button"; b.className = "fp-item" + (h === cur ? " on" : ""); var c = document.createElement("code"); c.textContent = h; b.appendChild(c); b.setAttribute("data-sql", h); rec.appendChild(b); });
  }
  // Saved filters: kept on the account (olf.live.saved syncs like the other preferences).
  var SVK = "olf.live.saved", svl = $("fp-saved-list");
  function savedList() { try { return JSON.parse(localStorage.getItem(SVK) || "[]"); } catch (e) { return []; } }
  function drawSaved() {
    if (!svl) return; svl.textContent = ""; var l = savedList();
    if (!l.length) { var p = document.createElement("p"); p.className = "muted small"; p.textContent = "No saved filters yet."; svl.appendChild(p); return; }
    l.forEach(function (h, i) {
      var row = document.createElement("div"); row.className = "fp-row";
      var b = document.createElement("button"); b.type = "button"; b.className = "fp-item"; b.setAttribute("data-sql", h); var c = document.createElement("code"); c.textContent = h; b.appendChild(c);
      var x = document.createElement("button"); x.type = "button"; x.className = "iconbtn"; x.setAttribute("aria-label", "Remove saved filter"); x.textContent = "\u00d7";
      x.addEventListener("click", function () { var a = savedList(); a.splice(i, 1); try { localStorage.setItem(SVK, JSON.stringify(a)); } catch (e) { /* ignore */ } drawSaved(); });
      row.appendChild(b); row.appendChild(x); svl.appendChild(row);
    });
  }
  var svb = $("fp-save");
  if (svb) svb.addEventListener("click", function () {
    var v = q.value.trim(); if (!v) { q.focus(); return; }
    var a = savedList().filter(function (x) { return x !== v; }); a.unshift(v);
    try { localStorage.setItem(SVK, JSON.stringify(a.slice(0, 50))); } catch (e) { /* ignore */ } drawSaved();
  });
  drawSaved();
  if (tree().hasAttribute("data-poll")) setInterval(function () { if (live && !document.hidden) refresh(); }, 3000);
  try {  // put this tab's view back, unless the link asks for something specific. The list may be filled by the first refresh,
    // so wait (up to 5 s) for the selected row before reopening it and restoring the scroll.
    var vstate = JSON.parse(sessionStorage.getItem(VK) || "null");  // not "view": that name holds the timeline extent
    if (vstate && !/[?&]sql=/.test(location.search)) {
      Object.keys(vstate.open || {}).forEach(function (k) { open[k] = vstate.open[k]; });
      var vsel = vstate.sel ? String(vstate.sel).replace(/[^0-9a-f]/gi, "") : "";
      var finish = function () {
        layout();
        var back = vsel && tree().querySelector('.row[data-id="' + vsel + '"]');
        if (vsel && !back) return false;
        if (back) show(back);
        if (viewHost && typeof vstate.top === "number") { viewHost.scrollTop = vstate.top; keepScroll = true; keepTop = vstate.top; }
        return true;
      };
      if (!finish()) {
        var mo = new MutationObserver(function () { if (finish()) mo.disconnect(); });
        mo.observe(views, { childList: true, subtree: true });
        setTimeout(function () { mo.disconnect(); }, 5000);
      }
    }
  } catch (e) { /* ignore a bad saved value */ }
})();
/* tenancy: copy buttons, confirm-before-submit forms, hide the first-run help once rows exist */
(function () {
  document.addEventListener("click", function (e) {
    var b = e.target.closest("button[data-copy-target]"); if (!b) return;
    var el = document.getElementById(b.dataset.copyTarget); if (!el) return;
    try { navigator.clipboard.writeText(el.textContent); b.textContent = "Copied"; setTimeout(function () { b.textContent = "Copy"; }, 1500); } catch (x) {}
  });
  document.addEventListener("submit", function (e) {
    var m = e.target.getAttribute && e.target.getAttribute("data-confirm");
    if (m && !window.confirm(m)) e.preventDefault();
  });
  var fr = document.getElementById("firstrun");
  if (fr) setInterval(function () { if (document.querySelector("#tree .row")) fr.hidden = true; }, 3000);
})();
