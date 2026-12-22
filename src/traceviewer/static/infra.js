// Fills the CPU and memory cells of the Containers tab after the page has loaded (sampling is slow). Text only, no HTML from data.
(function () {
  var body = document.getElementById("boxes"); if (!body) return;
  function mb(n) { return n >= 1073741824 ? (n / 1073741824).toFixed(1) + " GB" : Math.round(n / 1048576) + " MB"; }
  function put(td, text, pct) { td.textContent = text; td.className = td.className.replace(/\bhot\b/g, "").trim() + (pct >= 85 ? " hot" : ""); }
  fetch(body.dataset.api).then(function (r) { return r.ok ? r.json() : Promise.reject(); }).then(function (d) {
    Array.prototype.forEach.call(body.rows, function (tr) {
      var cpu = tr.querySelector(".cpu"), mem = tr.querySelector(".mem"); if (!cpu) return;
      var u = d[cpu.dataset.id];
      if (!u) { if (cpu.textContent === "...") { cpu.textContent = "-"; mem.textContent = "-"; } return; }
      put(cpu, u.cpu + "%", u.cpu); put(mem, mb(u.mem) + (u.mem_limit && u.mem_limit < 1e13 ? " / " + mb(u.mem_limit) : ""), u.mem_pct);
    });
  }).catch(function () { Array.prototype.forEach.call(body.querySelectorAll(".cpu,.mem"), function (td) { td.textContent = "-"; }); });
})();
