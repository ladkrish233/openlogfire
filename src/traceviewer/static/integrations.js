(function () {
  var q = document.getElementById("int-q"), st = document.getElementById("int-status"), tags = document.getElementById("int-tags");
  if (!q) return;
  function apply() {
    var text = q.value.trim().toLowerCase(), status = st.value, on = [];
    tags.querySelectorAll("[aria-pressed=true]").forEach(function (b) { on.push(b.getAttribute("data-tag")); });
    var shown = 0, groupShown = {};
    document.querySelectorAll("#int-body .introw").forEach(function (r) {
      var have = r.getAttribute("data-tags").split("|");
      var ok = (!text || r.getAttribute("data-text").indexOf(text) >= 0) && (!status || r.getAttribute("data-status") === status) && on.every(function (t) { return have.indexOf(t) >= 0; });
      r.hidden = !ok; if (ok) shown++;
      var g = r.previousElementSibling; while (g && !g.classList.contains("intgroup")) g = g.previousElementSibling;
      if (g && ok) groupShown[g.getAttribute("data-group")] = true;
    });
    document.querySelectorAll("#int-body .intgroup").forEach(function (g) { g.hidden = !groupShown[g.getAttribute("data-group")]; });
    document.getElementById("int-none").hidden = shown > 0;
  }
  q.addEventListener("input", apply); st.addEventListener("change", apply);
  tags.addEventListener("click", function (e) {
    var b = e.target.closest(".tagchip"); if (!b) return;
    b.setAttribute("aria-pressed", b.getAttribute("aria-pressed") === "true" ? "false" : "true"); apply();
  });
  document.querySelectorAll("[data-copy]").forEach(function (b) {
    b.addEventListener("click", function () {
      var t = document.getElementById(b.getAttribute("data-copy"));
      if (navigator.clipboard && t) navigator.clipboard.writeText(t.textContent).then(function () { b.textContent = "Copied"; setTimeout(function () { b.textContent = "Copy"; }, 1500); });
    });
  });
})();
