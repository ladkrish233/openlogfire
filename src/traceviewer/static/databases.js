// Databases page: the table list is server-rendered; clicking a row fetches that table's rows
// from /api/databases/tables/{schema}/{table} and draws them below. CSP is script-src 'self':
// no inline scripts, no eval, and no innerHTML with data -- everything is built with textContent.
(function () {
  var page = document.getElementById("dbpage");
  if (!page) return;
  var base = page.dataset.base, tq = page.dataset.tq || "";
  var host = document.getElementById("pgrows"), body = document.getElementById("pgrows-body");
  var list = document.getElementById("rows");
  if (!host || !body || !list) return;
  function el(tag, cls, text) { var e = document.createElement(tag); if (cls) e.className = cls; if (text != null) e.textContent = text; return e; }
  function fmt(v) { return v === null ? "NULL" : String(v); }

  function draw(res, schema, table) {
    body.textContent = "";
    var note = schema + "." + table + " - " + res.rows.length + " row" + (res.rows.length === 1 ? "" : "s") + (res.truncated ? " (more available)" : "");
    body.appendChild(el("p", "muted small", note));
    var t = el("table", "grid"), hd = el("thead"), hr = el("tr");
    res.columns.forEach(function (c) { var th = el("th", "", c.name); th.title = c.type + (c.nullable ? "" : ", not null"); hr.appendChild(th); });
    hd.appendChild(hr); t.appendChild(hd);
    var tb = el("tbody");
    res.rows.forEach(function (r) { var tr = el("tr"); r.forEach(function (v) { tr.appendChild(el("td", "", fmt(v))); }); tb.appendChild(tr); });
    t.appendChild(tb); body.appendChild(t);
    host.hidden = false;
  }

  function load(schema, table) {
    body.textContent = "Loading..."; host.hidden = false;
    fetch(base + "/api/databases/tables/" + encodeURIComponent(schema) + "/" + encodeURIComponent(table) + tq)
      .then(function (r) { return r.json().then(function (j) { return { ok: r.ok, j: j }; }); })
      .then(function (x) {
        if (!x.ok) { body.textContent = ""; body.appendChild(el("p", "err small", x.j.detail || "The request failed.")); return; }
        draw(x.j, schema, table);
      })
      .catch(function () { body.textContent = ""; body.appendChild(el("p", "err small", "Could not reach the server.")); });
  }

  Array.prototype.forEach.call(list.rows, function (tr) {
    tr.style.cursor = "pointer";
    tr.addEventListener("click", function () { load(tr.dataset.schema, tr.dataset.table); });
    tr.addEventListener("keydown", function (e) { if (e.key === "Enter" || e.key === " ") { e.preventDefault(); load(tr.dataset.schema, tr.dataset.table); } });
  });
})();
