(function () {
  var tabs = document.getElementById("acttabs");
  if (!tabs) return;
  tabs.addEventListener("click", function (e) {
    var b = e.target.closest("[data-chart]"); if (!b) return;
    tabs.querySelectorAll("[data-chart]").forEach(function (x) { x.setAttribute("aria-pressed", x === b ? "true" : "false"); });
    document.querySelectorAll(".actpane").forEach(function (p) { p.hidden = p.getAttribute("data-pane") !== b.getAttribute("data-chart"); });
  });
})();
