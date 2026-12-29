// Shared trace: click a span to load its details (server-rendered, same panel as Live, read-only); tabs and views work as in Live.
(function () {
  var root = document.getElementById("share"); if (!root) return;
  var panel = document.getElementById("share-panel"), token = root.getAttribute("data-token");
  function show(id) {
    document.querySelectorAll(".srow").forEach(function (b) { b.classList.toggle("on", b.getAttribute("data-span") === id); });
    fetch("/share/" + encodeURIComponent(token) + "/spans/" + encodeURIComponent(id), { credentials: "omit" })
      .then(function (r) { return r.ok ? r.text() : Promise.reject(); })
      .then(function (html) { panel.innerHTML = html; })  // our own escaped template output
      .catch(function () { panel.textContent = "Could not load this span."; });
  }
  root.addEventListener("click", function (e) {
    var row = e.target.closest(".srow"); if (row) { show(row.getAttribute("data-span")); return; }
    var tab = e.target.closest("[data-tab]");
    if (tab) {
      panel.querySelectorAll("[data-tab]").forEach(function (t) { t.setAttribute("aria-selected", String(t === tab)); });
      panel.querySelectorAll("[data-pane]").forEach(function (p) { p.hidden = p.getAttribute("data-pane") !== tab.getAttribute("data-tab"); });
      return;
    }
    var v = e.target.closest("[data-view]");
    if (v) {
      v.parentNode.querySelectorAll("[data-view]").forEach(function (x) { x.setAttribute("aria-pressed", String(x === v)); });
      panel.querySelectorAll("[data-viewpane]").forEach(function (p) { p.hidden = p.getAttribute("data-viewpane") !== v.getAttribute("data-view"); });
    }
  });
  if (root.getAttribute("data-first")) show(root.getAttribute("data-first"));
})();
