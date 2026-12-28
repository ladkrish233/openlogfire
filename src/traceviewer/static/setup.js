/* Add data: filter the setup guides; "Stuck? Ask AI" asks a Gateway model. */
(function () {
  var q = document.getElementById("setup-q");
  if (q) q.addEventListener("input", function () {
    var v = q.value.trim().toLowerCase();
    document.querySelectorAll(".setupcard").forEach(function (c) { c.hidden = v && c.getAttribute("data-text").indexOf(v) < 0; });
  });
  var f = document.getElementById("setup-ask"), out = document.getElementById("setup-ans");
  if (f) f.addEventListener("submit", function (e) {
    e.preventDefault();
    var v = document.getElementById("setup-ask-q").value.trim(); if (!v) return;
    out.hidden = false; out.textContent = "Thinking...";
    fetch(f.getAttribute("data-api"), { method: "POST", credentials: "same-origin", headers: { "content-type": "application/json" }, body: JSON.stringify({ question: v }) })
      .then(function (r) { return r.json().then(function (j) { return { ok: r.ok, j: j }; }); })
      .then(function (x) { out.textContent = x.ok ? x.j.answer : (x.j.detail || "No answer."); })
      .catch(function () { out.textContent = "The model could not be reached."; });
  });
})();
