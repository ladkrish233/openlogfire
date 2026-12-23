(function () {
  var box = document.getElementById("sbx"), run = document.getElementById("sbx-run"); if (!box || !run) return;
  var code = document.getElementById("sbx-code"), stat = document.getElementById("sbx-stat"), out = document.getElementById("sbx-stdout"), err = document.getElementById("sbx-stderr");
  function go() {
    run.disabled = true; stat.textContent = "Running..."; out.hidden = err.hidden = true;
    fetch(box.dataset.url, { method: "POST", headers: { "content-type": "application/json" }, body: JSON.stringify({ code: code.value }) })
      .then(function (r) { return r.json().then(function (j) { return { ok: r.ok, j: j }; }); })
      .then(function (x) {
        run.disabled = false;
        if (!x.ok) { stat.textContent = x.j.detail || "The run failed."; return; }
        var j = x.j; stat.textContent = (j.timed_out ? "Stopped: time limit" : "Exit " + j.exit_code) + " · " + j.ms + " ms";
        if (j.stdout) { out.textContent = j.stdout; out.hidden = false; }
        if (j.stderr) { err.textContent = j.stderr; err.hidden = false; }
      }).catch(function () { run.disabled = false; stat.textContent = "Could not reach the server."; });
  }
  run.addEventListener("click", go);
  code.addEventListener("keydown", function (e) { if ((e.ctrlKey || e.metaKey) && e.key === "Enter") { e.preventDefault(); go(); } });
})();
