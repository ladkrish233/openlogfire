(function () {
  var form = document.getElementById("logform"), body = document.getElementById("logbody"), live = document.getElementById("log-live"), src = document.getElementById("log-src");
  if (!form) return;
  var KEY = "olf.logcols", colsIn = document.getElementById("log-cols");
  // Remember the chosen columns per browser, like Logfire. A URL without ?cols= picks up the saved choice.
  try {
    var saved = localStorage.getItem(KEY);
    if (saved && !/[?&]cols=/.test(location.search) && saved !== colsIn.value) { colsIn.value = saved; form.requestSubmit(); return; }
  } catch (e) { /* storage blocked: defaults */ }
  function setCols(list) {
    colsIn.value = list.join(",");
    try { localStorage.setItem(KEY, colsIn.value); } catch (e) { /* ignore */ }
    form.requestSubmit();
  }
  var menu = document.getElementById("log-colmenu");
  menu.addEventListener("change", function (e) {
    var cb = e.target.closest("[data-col]"); if (!cb) return;
    var list = colsIn.value ? colsIn.value.split(",") : [], k = cb.getAttribute("data-col");
    list = list.filter(function (x) { return x !== k; });
    if (cb.checked) list.push(k);
    setCols(list);
  });
  document.getElementById("log-cols-reset").addEventListener("click", function () {
    try { localStorage.removeItem(KEY); } catch (e) { /* ignore */ }
    colsIn.value = "time,message"; form.requestSubmit();
  });
  var filter = document.getElementById("log-colfilter"), list = document.getElementById("log-collist");
  filter.addEventListener("input", function () {
    var q = filter.value.toLowerCase();
    Array.prototype.forEach.call(list.children, function (l) { l.hidden = q && l.textContent.toLowerCase().indexOf(q) < 0; });
  });
  filter.addEventListener("keydown", function (e) { if (e.key === "Enter") e.preventDefault(); });

  src.addEventListener("click", function (e) {
    var b = e.target.closest("[data-src]"); if (!b) return;
    document.getElementById("log-source").value = b.getAttribute("data-src"); form.requestSubmit();
  });
  document.getElementById("log-find").addEventListener("click", function () { var q = document.getElementById("log-q"); q.focus(); q.select(); });
  var scroller = document.getElementById("logscroll");
  document.getElementById("log-newest").addEventListener("click", function () { scroller.scrollTo({ top: 0, behavior: "smooth" }); });

  var timer = null;
  function refresh() {
    var p = new URLSearchParams(new FormData(form)); p.set("frag", "1");
    fetch(form.getAttribute("action").split("?")[0] + "?" + p.toString(), { credentials: "same-origin" })
      .then(function (r) { return r.ok ? r.text() : null; })
      .then(function (h) { if (h !== null) body.innerHTML = h; });
  }
  live.addEventListener("click", function () {
    var on = live.getAttribute("aria-pressed") !== "true";
    live.setAttribute("aria-pressed", String(on));
    if (timer) { clearInterval(timer); timer = null; }
    if (on) { refresh(); timer = setInterval(refresh, 4000); }
  });

  // Summarize with AI: a Gateway model reads the newest matching logs.
  var sum = document.getElementById("log-sum"), sumBody = document.getElementById("log-sum-body"), sumMeta = document.getElementById("log-sum-meta"), ai = document.getElementById("log-ai");
  document.getElementById("log-sum-x").addEventListener("click", function () { sum.hidden = true; });
  ai.addEventListener("click", function () {
    var f = new FormData(form), payload = {};
    ["window", "source", "level", "q", "end"].forEach(function (k) { payload[k] = f.get(k) || ""; });
    sum.hidden = false; sumBody.textContent = "Reading the logs..."; sumMeta.textContent = ""; ai.disabled = true;
    fetch(form.getAttribute("data-api"), { method: "POST", credentials: "same-origin", headers: { "content-type": "application/json" }, body: JSON.stringify(payload) })
      .then(function (r) { return r.json().then(function (j) { return { ok: r.ok, j: j }; }); })
      .then(function (x) {
        ai.disabled = false;
        if (!x.ok) { sumBody.textContent = x.j.detail || "The summary could not be written."; return; }
        sumBody.textContent = x.j.summary; sumMeta.textContent = "Written by " + x.j.model + " from the newest " + x.j.count + " logs.";
      })
      .catch(function () { ai.disabled = false; sumBody.textContent = "The model could not be reached."; });
  });
})();
