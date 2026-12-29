// SQL Workbench as a notebook: tabs of SQL / Markdown cells, run through POST /api/query. Everything is inserted with
// textContent (no HTML from data). The notebook is kept in this browser's localStorage, per project.
(function () {
  var root = document.querySelector(".sqlwb");
  if (!root) return;
  var base = root.dataset.base, tq = root.dataset.tq || "", maxRows = Number(root.dataset.max) || 1000;
  var examples = JSON.parse(root.dataset.examples || "[]"), windows = JSON.parse(root.dataset.windows || "[]");
  var WL = { "1h": "Last hour", "6h": "Last 6 hours", "24h": "Last day", "7d": "Last 7 days", "30d": "Last 30 days", "90d": "Last 90 days", all: "All time" };
  var $ = function (id) { return document.getElementById(id); };
  var KEY = "olf.nb:" + base, HKEY = "olf.sql.history";
  var nbEl = $("nb"), tabsEl = $("tabs"), state, focused = null;

  function el(tag, cls, text) { var e = document.createElement(tag); if (cls) e.className = cls; if (text != null) e.textContent = text; return e; }
  function btn(label, cls, title, fn) { var b = el("button", cls, label); b.type = "button"; if (title) { b.title = title; b.setAttribute("aria-label", title); } b.addEventListener("click", fn); return b; }
  var newSql = function (text) { return { t: "sql", text: text || (examples[0] && examples[0][1]) || "SELECT 1", win: "24h", lim: 100 }; };
  var newMd = function () { return { t: "md", text: "## Notes\n\nWrite **markdown** here." }; };

  // ---- persistence: results are not saved, only the notebook itself
  function save() { try { localStorage.setItem(KEY, JSON.stringify(state, function (k, v) { return k === "res" ? undefined : v; })); } catch (e) { /* storage may be unavailable */ } }
  function load() {
    var s = null; try { s = JSON.parse(localStorage.getItem(KEY)); } catch (e) { /* ignore */ }
    if (!s || !s.tabs || !s.tabs.length) s = { tabs: [{ name: "Tab", cells: [newSql()] }], cur: 0 };
    s.cur = Math.min(Math.max(0, s.cur | 0), s.tabs.length - 1); return s;
  }
  state = load();
  var q = new URLSearchParams(location.search).get("q");  // a link such as Agents -> "Query runs" opens its query in a new tab
  if (q) { state.tabs.push({ name: "Query", cells: [newSql(q)] }); state.cur = state.tabs.length - 1; save(); history.replaceState(null, "", location.pathname); }
  var tab = function () { return state.tabs[state.cur]; };

  // ---- history (shared by all cells)
  function remember(sql) {
    try { var h = JSON.parse(localStorage.getItem(HKEY) || "[]").filter(function (x) { return x !== sql; }); h.unshift(sql); localStorage.setItem(HKEY, JSON.stringify(h.slice(0, 15))); } catch (e) { /* convenience only */ }
    drawHistory();
  }
  function drawHistory() {
    var ul = $("history"); if (!ul) return; ul.textContent = "";
    var h = []; try { h = JSON.parse(localStorage.getItem(HKEY) || "[]"); } catch (e) { /* ignore */ }
    $("hist-empty").hidden = h.length > 0;
    h.forEach(function (sql) {
      var li = el("li"), b = btn(sql.replace(/\s+/g, " ").slice(0, 70), "linkbtn", "", function () {
        var c = focused && tab().cells.indexOf(focused) >= 0 ? focused : tab().cells.filter(function (x) { return x.t === "sql"; })[0];
        if (!c) { c = newSql(sql); tab().cells.push(c); } else { c.text = sql; }
        save(); render();
      });
      b.title = sql; li.appendChild(b); ul.appendChild(li);
    });
  }

  // ---- results
  function drawResult(res, box, stat, csv) {
    box.textContent = "";
    var t = el("table"), hd = el("thead"), hr = el("tr");
    res.columns.forEach(function (c) { hr.appendChild(el("th", "", c)); });
    hd.appendChild(hr); t.appendChild(hd);
    var tb = el("tbody");
    res.rows.forEach(function (row) {
      var tr = el("tr");
      row.forEach(function (v, i) {
        var td = el("td"), col = res.columns[i];
        if (v === null) { td.textContent = "NULL"; td.className = "null"; }
        else if (col === "trace_id" && /^[0-9a-f]{32}$/.test(v)) { var a = el("a", "", v); a.href = base + "/traces/" + v + tq; td.appendChild(a); td.className = "mono"; }
        else { td.textContent = String(v); if (typeof v === "number") td.className = "num"; else if (String(v).length > 120) { td.title = String(v).slice(0, 2000); td.className = "clip"; } }
        tr.appendChild(td);
      });
      tb.appendChild(tr);
    });
    t.appendChild(tb); box.appendChild(t);
    if (!res.rows.length) box.appendChild(el("p", "muted", "No rows."));
    if (res.note) box.insertBefore(el("p", "toastnote qnote", res.note), box.firstChild);  // e.g. older days in cold storage left out
    stat.textContent = res.rows.length + " row" + (res.rows.length === 1 ? "" : "s") + (res.truncated ? " (more available: raise the limit or add LIMIT)" : "") + " in " + res.ms + " ms" + (res.engine === "duckdb" ? " (includes " + res.cold_days + " day" + (res.cold_days === 1 ? "" : "s") + " in cold storage)" : res.engine === "clickhouse" ? " on ClickHouse" : "");
    csv.hidden = !res.rows.length;
  }
  function downloadCsv(res) {
    var qt = function (v) { v = v === null ? "" : String(v); if (/^[=+\-@]/.test(v)) v = "'" + v; return '"' + v.replace(/"/g, '""') + '"'; };
    var csv = [res.columns.map(qt).join(",")].concat(res.rows.map(function (r) { return r.map(qt).join(","); })).join("\n");
    var a = el("a"); a.href = URL.createObjectURL(new Blob([csv], { type: "text/csv" })); a.download = "query.csv"; a.click();
  }
  function fmtOn() { try { return localStorage.getItem("olf.sql.fmt") === "1"; } catch (e) { return false; } }
  // A small formatter: clause keywords on their own lines and upper-cased; quoted text is left exactly as typed.
  function formatSql(sql) {
    var parts = sql.split(/('(?:[^']|'')*'|"(?:[^"]|"")*")/), KW = /\b(select|from|where|group by|order by|having|limit|left join|inner join|join|union all|union|with)\b/gi;
    return parts.map(function (p, i) {
      if (i % 2) return p;
      return p.replace(/\s+/g, " ").replace(KW, function (m) { return "\n" + m.toUpperCase(); }).replace(/\b(and|or|as|on|desc|asc|count|sum|avg|min|max|distinct|not|null|is|in|like|between|case|when|then|else|end)\b/gi, function (m) { return m.toUpperCase(); });
    }).join("").replace(/^\s*\n/, "").replace(/ +\n/g, "\n").replace(/\n\s+/g, "\n").trim();
  }
  function run(cell, ui, explain) {
    if (fmtOn() && ui.ta && !explain) { cell.text = formatSql(cell.text); ui.ta.value = cell.text; autoGrow(ui.ta); save(); }
    ui.err.hidden = true; ui.stat.textContent = "Running...";
    fetch(base + "/api/query" + tq, { method: "POST", headers: { "content-type": "application/json" },
      body: JSON.stringify({ sql: cell.text, window: cell.win, limit: Number(cell.lim), explain: !!explain }) })
      .then(function (r) { return r.json().then(function (j) { return { ok: r.ok, j: j }; }); })
      .then(function (x) {
        if (!x.ok) { ui.out.textContent = ""; ui.stat.textContent = ""; ui.err.hidden = false; ui.err.textContent = x.j.detail || "The query failed."; cell.res = null; }
        else { cell.res = x.j; drawResult(x.j, ui.out, ui.stat, ui.csv); if (!explain) remember(cell.text); }
      })
      .catch(function () { ui.stat.textContent = ""; ui.err.hidden = false; ui.err.textContent = "Could not reach the server."; });
  }

  // ---- markdown (a small safe subset built with DOM nodes: headings, lists, bold, inline code, paragraphs)
  function inline(parent, s) {
    s.split(/(\*\*[^*]+\*\*|`[^`]+`)/).forEach(function (p) {
      if (!p) return;
      if (/^\*\*.+\*\*$/.test(p)) parent.appendChild(el("strong", "", p.slice(2, -2)));
      else if (/^`.+`$/.test(p)) parent.appendChild(el("code", "", p.slice(1, -1)));
      else parent.appendChild(document.createTextNode(p));
    });
  }
  function markdown(text, into) {
    into.textContent = ""; var list = null;
    text.split("\n").forEach(function (line) {
      var h = /^(#{1,3})\s+(.*)$/.exec(line), li = /^[-*]\s+(.*)$/.exec(line);
      if (li) { if (!list) { list = el("ul"); into.appendChild(list); } inline(list.appendChild(el("li")), li[1]); return; }
      list = null;
      if (h) inline(into.appendChild(el("h" + (h[1].length + 1))), h[2]);
      else if (line.trim()) inline(into.appendChild(el("p")), line);
    });
    if (!into.childNodes.length) into.appendChild(el("p", "muted", "Empty markdown cell: click Edit to write something."));
  }

  // ---- cells
  function move(cell, d) { var a = tab().cells, i = a.indexOf(cell), j = i + d; if (j < 0 || j >= a.length) return; a.splice(i, 1); a.splice(j, 0, cell); save(); render(); }
  function remove(cell) { var a = tab().cells; a.splice(a.indexOf(cell), 1); if (!a.length) a.push(newSql()); save(); render(); }
  function tools(cell) {
    var box = el("span", "celltools");
    box.appendChild(btn("↑", "iconmini", "Move up", function () { move(cell, -1); }));
    box.appendChild(btn("↓", "iconmini", "Move down", function () { move(cell, 1); }));
    box.appendChild(btn("✕", "iconmini del", "Delete cell", function () { remove(cell); }));
    return box;
  }
  function autoGrow(ta) { ta.style.height = "auto"; ta.style.height = Math.max(92, ta.scrollHeight + 2) + "px"; }

  function sqlCell(cell) {
    var card = el("div", "card cell sqlcell"), ui = {};
    var head = el("div", "ed-head"); head.appendChild(el("span", "muted small", "Write a query")); head.appendChild(el("span", "grow"));
    var ex = el("details", "menu-d"), sm = el("summary", "", "Examples"), menu = el("div", "menu");
    var ta = el("textarea");
    examples.forEach(function (e) { menu.appendChild(btn(e[0], "ex", "", function () { cell.text = e[1]; ta.value = e[1]; autoGrow(ta); ex.open = false; save(); ta.focus(); })); });
    ex.appendChild(sm); ex.appendChild(menu); head.appendChild(ex);
    var ai = el("details", "menu-d aibox"), aism = el("summary", "", "Ask AI"), aib = el("div", "menu aimenu"), aiq = el("input"), aigo = btn("Write SQL", "primary", "", function () { askAi(); }), aist = el("span", "muted small");
    aiq.type = "text"; aiq.maxLength = 1000; aiq.placeholder = "e.g. slowest agent runs this week"; aiq.setAttribute("aria-label", "Ask in plain English");
    aiq.addEventListener("keydown", function (e) { if (e.key === "Enter") { e.preventDefault(); askAi(); } });
    aib.appendChild(aiq); aib.appendChild(aigo); aib.appendChild(aist); ai.appendChild(aism); ai.appendChild(aib); head.appendChild(ai);
    function askAi() {
      var q = aiq.value.trim(); if (!q) return; aist.textContent = "Writing..."; aigo.disabled = true;
      fetch(base + "/api/sql/ai" + tq, { method: "POST", headers: { "content-type": "application/json" }, body: JSON.stringify({ question: q }) })
        .then(function (r) { return r.json().then(function (j) { return { ok: r.ok, j: j }; }); })
        .then(function (x) {
          aigo.disabled = false;
          if (!x.ok) { aist.textContent = x.j.detail || "The assistant could not answer."; return; }
          cell.text = x.j.sql; ta.value = x.j.sql; autoGrow(ta); save(); aist.textContent = "Written by " + x.j.model + ". Check it, then Run."; ta.focus();
        }).catch(function () { aigo.disabled = false; aist.textContent = "The assistant could not be reached."; });
    }
    var wl = el("label", "inl"); wl.appendChild(document.createTextNode("Time window "));
    var ws = el("select"); windows.forEach(function (w) { var o = el("option", "", WL[w] || w); o.value = w; if (w === cell.win) o.selected = true; ws.appendChild(o); });
    ws.setAttribute("aria-label", "Time window"); ws.addEventListener("change", function () { cell.win = ws.value; save(); }); wl.appendChild(ws); head.appendChild(wl); head.appendChild(tools(cell));
    ta.value = cell.text; ta.spellcheck = false; ta.rows = 4; ta.setAttribute("aria-label", "SQL query"); ui.ta = ta;
    ta.addEventListener("input", function () { cell.text = ta.value; autoGrow(ta); save(); });
    ta.addEventListener("focus", function () { focused = cell; });
    ta.addEventListener("keydown", function (e) { if ((e.ctrlKey || e.metaKey) && e.key === "Enter") { e.preventDefault(); run(cell, ui, false); } });
    var foot = el("div", "ed-foot"), rb = btn("Run ", "primary", "", function () { run(cell, ui, false); }); rb.appendChild(el("kbd", "", "Ctrl+Enter"));
    foot.appendChild(rb);
    var ll = el("label", "inl"); ll.appendChild(document.createTextNode("Limit "));
    var ls = el("select"); [100, 500, maxRows].forEach(function (n) { var o = el("option", "", String(n)); o.value = n; if (Number(cell.lim) === n) o.selected = true; ls.appendChild(o); });
    ls.setAttribute("aria-label", "Limit"); ls.addEventListener("change", function () { cell.lim = Number(ls.value); save(); }); ll.appendChild(ls); foot.appendChild(ll);
    foot.appendChild(btn("Explain", "", "", function () { run(cell, ui, true); }));
    // Undo / Redo (the textarea's own history), Auto-format on run, Share query: as in Logfire's editor toolbar
    foot.appendChild(btn("\u21b6", "iconmini", "Undo", function () { ta.focus(); document.execCommand("undo"); }));
    foot.appendChild(btn("\u21b7", "iconmini", "Redo", function () { ta.focus(); document.execCommand("redo"); }));
    var fl = el("label", "inl"), fc = el("input"); fc.type = "checkbox"; fc.checked = fmtOn(); fc.addEventListener("change", function () { try { localStorage.setItem("olf.sql.fmt", fc.checked ? "1" : "0"); } catch (e) { /* ignore */ } });
    fl.appendChild(fc); fl.appendChild(document.createTextNode(" Auto-format on run")); foot.appendChild(fl);
    foot.appendChild(btn("Share query", "", "Copy a link that opens this query", function () {
      var u = new URL(location.href); u.search = ""; u.searchParams.set("q", ta.value); var t = new URLSearchParams(tq.replace(/^\?/, "")).get("token"); if (t) u.searchParams.set("token", t);
      var done = function () { ui.stat.textContent = "Link copied"; };
      if (navigator.clipboard) navigator.clipboard.writeText(u.href).then(done, function () { prompt("Copy this link", u.href); }); else prompt("Copy this link", u.href);
    }));
    ui.csv = btn("Download CSV", "", "", function () { if (cell.res) downloadCsv(cell.res); }); ui.csv.hidden = true; foot.appendChild(ui.csv);
    foot.appendChild(el("span", "grow")); ui.stat = el("span", "muted small"); ui.stat.setAttribute("role", "status"); foot.appendChild(ui.stat);
    ui.err = el("div", "reveal err"); ui.err.setAttribute("role", "alert"); ui.err.hidden = true; ui.out = el("div", "results");
    card.appendChild(head); card.appendChild(ta); card.appendChild(foot); card.appendChild(ui.err); card.appendChild(ui.out);
    if (cell.res) drawResult(cell.res, ui.out, ui.stat, ui.csv);
    setTimeout(function () { autoGrow(ta); }, 0);
    return card;
  }
  function mdCell(cell) {
    var card = el("div", "card cell mdcell"), view = el("div", "mdview"), ta = el("textarea"), head = el("div", "ed-head");
    head.appendChild(el("span", "muted small", "Markdown")); head.appendChild(el("span", "grow"));
    var editing = !cell.text;
    var toggle = btn(editing ? "Preview" : "Edit", "", "", function () { editing = !editing; paint(); });
    head.appendChild(toggle); head.appendChild(tools(cell));
    ta.value = cell.text; ta.spellcheck = false; ta.setAttribute("aria-label", "Markdown");
    ta.addEventListener("input", function () { cell.text = ta.value; autoGrow(ta); save(); });
    function paint() { toggle.textContent = editing ? "Preview" : "Edit"; ta.hidden = !editing; view.hidden = editing; if (!editing) markdown(cell.text, view); else autoGrow(ta); }
    card.appendChild(head); card.appendChild(ta); card.appendChild(view); paint();
    return card;
  }

  // ---- tabs and page
  function render() {
    nbEl.textContent = "";
    tab().cells.forEach(function (c) { nbEl.appendChild(c.t === "md" ? mdCell(c) : sqlCell(c)); });
    tabsEl.textContent = "";
    state.tabs.forEach(function (t, i) {
      var b = btn(t.name || "Tab", "nbtab", "", function () { if (state.cur === i) return; state.cur = i; save(); render(); });
      b.setAttribute("role", "tab"); b.setAttribute("aria-selected", String(i === state.cur));
      if (i === state.cur) {
        b.title = "Double-click to rename";
        b.addEventListener("dblclick", function () { var n = prompt("Tab name", t.name); if (n && n.trim()) { t.name = n.trim().slice(0, 30); save(); render(); } });
      }
      tabsEl.appendChild(b);
      if (i === state.cur && state.tabs.length > 1) tabsEl.appendChild(btn("✕", "iconmini tabx", "Close tab", function () { state.tabs.splice(i, 1); state.cur = Math.max(0, i - 1); save(); render(); }));
    });
    tabsEl.appendChild(btn("+", "iconmini", "New tab", function () { state.tabs.push({ name: "Tab", cells: [newSql()] }); state.cur = state.tabs.length - 1; save(); render(); }));
  }
  $("add-sql").addEventListener("click", function () { tab().cells.push(newSql()); save(); render(); });
  $("add-md").addEventListener("click", function () { tab().cells.push(newMd()); save(); render(); });
  Array.prototype.forEach.call(document.querySelectorAll(".ptabs button"), function (b) {
    b.addEventListener("click", function () {
      Array.prototype.forEach.call(document.querySelectorAll(".ptabs button"), function (x) { x.setAttribute("aria-selected", String(x === b)); });
      Array.prototype.forEach.call(document.querySelectorAll(".wb-side [data-pane]"), function (p) { p.hidden = p.dataset.pane !== b.dataset.p; });
    });
  });
  drawHistory(); render();
})();
