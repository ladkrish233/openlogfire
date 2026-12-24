/* Fleet policy editor: filter the component catalog by text and platform, open a component's config when it is
   switched on, and preview which signals reach an exporter. */
(function () {
  var form = document.getElementById("policyform"); if (!form) return;
  var platform = document.getElementById("pol-platform");
  function filter() {
    var pl = platform ? platform.value : "";
    document.querySelectorAll(".complist").forEach(function (list) {
      var q = (document.querySelector('.compfilter[data-sec="' + list.getAttribute("data-sec") + '"]') || {}).value || "";
      q = q.toLowerCase();
      Array.prototype.forEach.call(list.children, function (it) {
        var on = it.querySelector(".comphead input").checked;
        var okText = !q || it.getAttribute("data-text").indexOf(q) >= 0, okPl = !pl || it.getAttribute("data-platforms").split(" ").indexOf(pl) >= 0;
        it.hidden = !on && !(okText && okPl);
      });
    });
  }
  function preview() {
    var box = document.getElementById("sigprev"); box.textContent = "";
    ["traces", "metrics", "logs"].forEach(function (s) {
      var rec = [], exp = [];
      document.querySelectorAll(".compitem").forEach(function (it) {
        var head = it.querySelector(".comphead input"), sig = it.querySelector('input[name$=".sig.' + s + '"]');
        if (!head.checked || !sig || !sig.checked) return;
        var sec = head.name.split(".")[0], type = head.name.split(".")[1];
        if (sec === "receivers") rec.push(type); else if (sec === "exporters") exp.push(type);
      });
      var row = document.createElement("div"); row.className = "sigrow";
      var dot = document.createElement("i"); dot.className = "sigdot sig-" + s; row.appendChild(dot);
      var b = document.createElement("b"); b.textContent = s[0].toUpperCase() + s.slice(1); row.appendChild(b);
      var t = document.createElement("span"); t.className = "muted small";
      t.textContent = rec.length && exp.length ? rec.join(", ") + " → " + exp.join(", ") : rec.length ? "no exporter takes " + s : "No receiver enabled";
      row.appendChild(t); box.appendChild(row);
    });
  }
  form.addEventListener("change", function (e) {
    var head = e.target.closest(".comphead input[name$='.on']");
    if (head) { var it = head.closest(".compitem"); it.classList.toggle("on", head.checked); it.querySelector(".compcfg").open = head.checked; }
    filter(); preview();
  });
  document.querySelectorAll(".compfilter").forEach(function (f) { f.addEventListener("input", filter); f.addEventListener("keydown", function (e) { if (e.key === "Enter") e.preventDefault(); }); });
  if (platform) platform.addEventListener("change", filter);
  filter(); preview();
})();
