// Dashboards: the list page (create) and a dashboard page (panels = SQL queries drawn as stat / table / bar / line).
// Everything is inserted with textContent or SVG attributes (no HTML from data); writes go through /api/dashboards.
(function () {
  var $ = function (id) { return document.getElementById(id); };
  function el(tag, cls, text) { var e = document.createElement(tag); if (cls) e.className = cls; if (text != null) e.textContent = text; return e; }
  var SVG = "http://www.w3.org/2000/svg";
  function svg(tag, attrs) { var e = document.createElementNS(SVG, tag); Object.keys(attrs || {}).forEach(function (k) { e.setAttribute(k, attrs[k]); }); return e; }
  function api(base, tq, path, method, body) {
    return fetch(base + "/api/dashboards" + path + tq, { method: method, headers: { "content-type": "application/json" }, body: body ? JSON.stringify(body) : undefined })
      .then(function (r) { if (r.status === 204) return null; return r.json().then(function (j) { if (!r.ok) throw new Error(j.detail || "The request failed."); return j; }); });
  }

  // ---- list page
  var list = document.querySelector(".dashlist");
  if (list) {
    var base = list.dataset.base, tq = list.dataset.tq || "", form = $("new-form"), nameEl = $("new-name"), nerr = $("new-err");
    var openBtn = $("new-dash");
    if (openBtn) openBtn.addEventListener("click", function () { form.hidden = false; nameEl.focus(); });
    $("new-cancel") && $("new-cancel").addEventListener("click", function () { form.hidden = true; nerr.textContent = ""; });
    form.addEventListener("submit", function (e) {
      e.preventDefault(); nerr.textContent = "";
      api(base, tq, "", "POST", { name: nameEl.value, panels: [] }).then(function (d) { location.href = base + "/dashboards/" + d.id + tq; })
        .catch(function (x) { nerr.textContent = x.message; });
    });
    return;
  }

  // ---- dashboard page
  var root = $("dash");
  if (!root) return;
  var base2 = root.dataset.base, tq2 = root.dataset.tq || "", id = root.dataset.id, canWrite = root.dataset.write === "true";
  var panels = JSON.parse(root.dataset.panels || "[]"), labels = JSON.parse(root.dataset.labels || "{}");
  var vars = JSON.parse(root.dataset.vars || "[]"), cur = {}, qs = new URLSearchParams(location.search);
  // Dashboard variables: $name in a panel query becomes the picked value as a quoted SQL string.
  function sub(sql) {
    return sql.replace(/\$([A-Za-z_][A-Za-z0-9_]*)/g, function (m, n) {
      if (!Object.prototype.hasOwnProperty.call(cur, n)) return m;
      return "'" + String(cur[n]).replace(/'/g, "''") + "'";
    });
  }
  function options(v) {
    if (!v.sql) return Promise.resolve(v.values.slice());
    return fetch(base2 + "/api/query" + tq2, { method: "POST", headers: { "content-type": "application/json" }, body: JSON.stringify({ sql: v.sql, window: v.window, limit: 200 }) })
      .then(function (r) { return r.ok ? r.json() : { rows: [] }; })
      .then(function (j) { var seen = {}, out = []; j.rows.forEach(function (r) { var x = r[0] == null ? "" : String(r[0]); if (!seen[x]) { seen[x] = 1; out.push(x); } }); return out; })
      .catch(function () { return []; });
  }
  function buildBar() {
    var bar = $("varbar"); bar.textContent = ""; bar.hidden = !vars.length; cur = {};
    return Promise.all(vars.map(function (v) {
      return options(v).then(function (opts) {
        var want = qs.get("var-" + v.name), val = opts.indexOf(want) >= 0 ? want : (opts[0] || "");
        cur[v.name] = val;
        var lab = el("label", "selgrp", v.label + " "), sel = el("select"); sel.name = "var-" + v.name; sel.setAttribute("aria-label", v.label);
        opts.forEach(function (o) { var op = el("option", "", o === "" ? "(empty)" : o); op.value = o; if (o === val) op.selected = true; sel.appendChild(op); });
        if (!opts.length) { var none = el("option", "", "no options"); none.value = ""; sel.appendChild(none); }
        sel.addEventListener("change", function () {
          cur[v.name] = sel.value; qs.set("var-" + v.name, sel.value);
          history.replaceState(history.state, "", location.pathname + "?" + qs.toString()); draw();
        });
        lab.appendChild(sel); return lab;
      });
    })).then(function (labs) { labs.forEach(function (l) { bar.appendChild(l); }); });
  }
  var grid = $("panels"), pform = $("panel-form"), perr = $("panel-err"), editing = -1;

  var dragFrom = -1;
  function move(from, to) {
    if (to < 0 || to >= panels.length || from === to) return;
    var n = panels.slice(), p = n.splice(from, 1)[0]; n.splice(to, 0, p); persist(n);
  }
  function persist(next) {
    return api(base2, tq2, "/" + id, "PUT", { panels: next }).then(function (d) { panels = d.panels; draw(); });
  }
  function num(v) { return typeof v === "number" && isFinite(v) ? v : Number(v) || 0; }
  function fmt(v) { return typeof v === "number" ? (Math.abs(v) >= 1e4 ? v.toLocaleString() : String(Math.round(v * 1000) / 1000)) : v === null ? "NULL" : String(v); }

  function drawTable(res, into) {
    var t = el("table", "grid"), hd = el("thead"), hr = el("tr");
    res.columns.forEach(function (c) { hr.appendChild(el("th", "", c)); }); hd.appendChild(hr); t.appendChild(hd);
    var tb = el("tbody"); res.rows.slice(0, 50).forEach(function (r) { var tr = el("tr"); r.forEach(function (v) { var td = el("td", typeof v === "number" ? "num" : "", fmt(v)); tr.appendChild(td); }); tb.appendChild(tr); });
    t.appendChild(tb); into.appendChild(el("div", "pscroll")).appendChild(t);
  }
  function drawBars(res, into) {
    var rows = res.rows.slice(0, 20), max = Math.max.apply(null, rows.map(function (r) { return num(r[1]); }).concat([1]));
    var box = el("div", "bars");
    rows.forEach(function (r) {
      var line = el("div", "barline"), lab = el("span", "barlab", fmt(r[0])), track = el("span", "bartrack"), fill = el("i", "barfill");
      fill.style.width = (100 * num(r[1]) / max) + "%"; track.appendChild(fill); lab.title = fmt(r[0]);
      line.appendChild(lab); line.appendChild(track); line.appendChild(el("span", "barval", fmt(r[1]))); box.appendChild(line);
    });
    into.appendChild(box);
  }
  function drawLine(res, into) {
    var rows = res.rows, W = 400, H = 120, max = Math.max.apply(null, rows.map(function (r) { return num(r[1]); }).concat([1]));
    var s = svg("svg", { viewBox: "0 0 " + W + " " + H, class: "linechart", role: "img", "aria-label": "Line chart", preserveAspectRatio: "none" });
    var pts = rows.map(function (r, i) { return [rows.length < 2 ? W / 2 : i * W / (rows.length - 1), H - 6 - (H - 12) * num(r[1]) / max]; });
    if (pts.length > 1) s.appendChild(svg("polyline", { points: pts.map(function (p) { return p[0].toFixed(1) + "," + p[1].toFixed(1); }).join(" "), fill: "none", stroke: "#2563eb", "stroke-width": "2", "vector-effect": "non-scaling-stroke" }));
    pts.forEach(function (p) { s.appendChild(svg("circle", { cx: p[0].toFixed(1), cy: p[1].toFixed(1), r: "2.5", fill: "#2563eb" })); });
    into.appendChild(s);
    var ax = el("div", "lineaxis"); ax.appendChild(el("span", "", rows.length ? fmt(rows[0][0]) : "")); ax.appendChild(el("span", "", "max " + fmt(max))); ax.appendChild(el("span", "", rows.length ? fmt(rows[rows.length - 1][0]) : "")); into.appendChild(ax);
  }
  function runPanel(p, body) {
    body.textContent = "Loading...";
    fetch(base2 + "/api/query" + tq2, { method: "POST", headers: { "content-type": "application/json" }, body: JSON.stringify({ sql: sub(p.sql), window: p.window, limit: 500 }) })
      .then(function (r) { return r.json().then(function (j) { return { ok: r.ok, j: j }; }); })
      .then(function (x) {
        body.textContent = "";
        if (!x.ok) { body.appendChild(el("p", "err small", x.j.detail || "The query failed.")); return; }
        var res = x.j;
        if (!res.rows.length) { body.appendChild(el("p", "muted", "No rows.")); return; }
        if (p.kind === "stat") body.appendChild(el("div", "statnum", fmt(res.rows[0][0])));
        else if (p.kind === "bar" && res.columns.length > 1) drawBars(res, body);
        else if (p.kind === "line" && res.columns.length > 1) drawLine(res, body);
        else drawTable(res, body);
      })
      .catch(function () { body.textContent = ""; body.appendChild(el("p", "err small", "Could not reach the server.")); });
  }
  function iconBtn(text, title, fn) { var b = el("button", "iconmini", text); b.type = "button"; b.title = title; b.setAttribute("aria-label", title); b.addEventListener("click", fn); return b; }
  function draw() {
    grid.textContent = ""; $("no-panels").hidden = panels.length > 0;
    panels.forEach(function (p, i) {
      var card = el("article", "card panelcard kind-" + p.kind + " size-" + (p.size || "m")), head = el("header"), body = el("div", "pbody");
      head.appendChild(el("h3", "", p.title.replace(/\$([A-Za-z_][A-Za-z0-9_]*)/g, function (m, n) { return Object.prototype.hasOwnProperty.call(cur, n) ? cur[n] : m; }))); head.appendChild(el("span", "pill scope", p.kind)); head.appendChild(el("span", "muted small", labels[p.window] || p.window)); head.appendChild(el("span", "grow"));
      if (canWrite) {
        head.appendChild(iconBtn("◀", "Move earlier", function () { move(i, i - 1); }));
        head.appendChild(iconBtn("▶", "Move later", function () { move(i, i + 1); }));
        head.appendChild(iconBtn("⇔", "Change width", function () { var n = panels.slice(); n[i] = Object.assign({}, p, { size: { s: "m", m: "l", l: "s" }[p.size || "m"] }); persist(n); }));
        head.appendChild(iconBtn("✎", "Edit panel", function () { openForm(i); }));
        head.appendChild(iconBtn("✕", "Delete panel", function () { if (confirm("Delete this panel?")) persist(panels.filter(function (_, j) { return j !== i; })); }));
      }
      if (canWrite) {  // drag the header to move the panel, as in Logfire's dashboard editor
        head.draggable = true; head.title = "Drag to move";
        head.addEventListener("dragstart", function (e) { dragFrom = i; card.classList.add("dragging"); e.dataTransfer.effectAllowed = "move"; e.dataTransfer.setData("text/plain", String(i)); });
        head.addEventListener("dragend", function () { card.classList.remove("dragging"); grid.querySelectorAll(".dropat").forEach(function (c) { c.classList.remove("dropat"); }); });
        card.addEventListener("dragover", function (e) { if (dragFrom < 0 || dragFrom === i) return; e.preventDefault(); card.classList.add("dropat"); });
        card.addEventListener("dragleave", function () { card.classList.remove("dropat"); });
        card.addEventListener("drop", function (e) { e.preventDefault(); var from = dragFrom; dragFrom = -1; if (from >= 0 && from !== i) move(from, i); });
      }
      card.appendChild(head); card.appendChild(body); grid.appendChild(card); runPanel(p, body);
    });
  }
  function openForm(i) {
    editing = i; perr.textContent = "";
    var p = i >= 0 ? panels[i] : { title: "", kind: "table", window: "24h", sql: "", size: "m" };
    ["title", "kind", "window", "sql", "size"].forEach(function (k) { pform.elements[k].value = p[k] || (k === "size" ? "m" : ""); });
    pform.hidden = false; pform.elements.title.focus();
  }
  if (canWrite) {
    $("add-panel").addEventListener("click", function () { openForm(-1); });
    $("panel-cancel").addEventListener("click", function () { pform.hidden = true; });
    pform.addEventListener("submit", function (e) {
      e.preventDefault(); perr.textContent = "";
      var p = { title: pform.elements.title.value, kind: pform.elements.kind.value, window: pform.elements.window.value, sql: pform.elements.sql.value, size: pform.elements.size.value };
      var next = panels.slice(); if (editing >= 0) next[editing] = p; else next.push(p);
      persist(next).then(function () { pform.hidden = true; }).catch(function (x) { perr.textContent = x.message; });
    });
    $("rename").addEventListener("click", function () {
      var n = prompt("Dashboard name", root.dataset.name);
      if (n && n.trim()) api(base2, tq2, "/" + id, "PUT", { name: n.trim() }).then(function (d) { root.dataset.name = d.name; $("dash-title").textContent = d.name; document.title = d.name + " - Dashboards"; }).catch(function (x) { alert(x.message); });
    });
  }
  // ---- variables editor
  var vform = $("vars-form");
  function varRow(v) {
    var row = el("div", "fgrid varrow");
    [["name", "Name", "service", 40], ["label", "Label", "Service", 60], ["values", "Values (comma separated)", "api, worker", 2000]].forEach(function (f) {
      var l = el("label", "", f[1]), i = el("input"); i.name = f[0]; i.maxLength = f[3]; i.placeholder = f[2];
      i.value = f[0] === "values" ? (v.values || []).join(", ") : (v[f[0]] || ""); l.appendChild(i); row.appendChild(l);
    });
    var ql = el("label", "wide", "Options query (instead of values)"), q = el("textarea"); q.name = "sql"; q.rows = 2; q.maxLength = 4000; q.spellcheck = false;
    q.placeholder = "SELECT DISTINCT service_name FROM records"; q.value = v.sql || ""; ql.appendChild(q); row.appendChild(ql);
    var rm = el("button", "", "Remove"); rm.type = "button"; rm.addEventListener("click", function () { row.remove(); }); row.appendChild(rm);
    return row;
  }
  if (vform && canWrite) {
    $("edit-vars").addEventListener("click", function () {
      var rows = $("vars-rows"); rows.textContent = ""; $("vars-err").textContent = "";
      (vars.length ? vars : [{}]).forEach(function (v) { rows.appendChild(varRow(v)); });
      vform.hidden = false;
    });
    $("vars-add").addEventListener("click", function () { $("vars-rows").appendChild(varRow({})); });
    $("vars-cancel").addEventListener("click", function () { vform.hidden = true; });
    vform.addEventListener("submit", function (e) {
      e.preventDefault(); $("vars-err").textContent = "";
      var list = [].map.call($("vars-rows").querySelectorAll(".varrow"), function (r) {
        var g = function (n) { return r.querySelector("[name=" + n + "]").value.trim(); };
        return { name: g("name"), label: g("label"), sql: g("sql"), values: g("values") };
      }).filter(function (v) { return v.name || v.sql || v.values; });
      api(base2, tq2, "/" + id, "PUT", { variables: list }).then(function (d) { vars = d.variables; vform.hidden = true; return buildBar(); }).then(draw)
        .catch(function (x) { $("vars-err").textContent = x.message; });
    });
  }
  var del = $("del-dash");
  if (del) del.addEventListener("click", function () {
    if (confirm("Delete this dashboard and all its panels?")) api(base2, tq2, "/" + id, "DELETE").then(function () { location.href = base2 + "/dashboards" + tq2; }).catch(function (x) { alert(x.message); });
  });
  buildBar().then(draw);
})();
