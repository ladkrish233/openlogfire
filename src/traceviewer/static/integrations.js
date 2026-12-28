(function () {
  var q = document.getElementById("int-q"), st = document.getElementById("int-status"), tags = document.getElementById("int-tags");
  function apply() {
    if (!q) return;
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
  if (q) q.addEventListener("input", apply);
  if (st) st.addEventListener("change", apply);
  if (tags) tags.addEventListener("click", function (e) {
    var b = e.target.closest(".tagchip"); if (!b) return;
    b.setAttribute("aria-pressed", b.getAttribute("aria-pressed") === "true" ? "false" : "true"); apply();
  });
  document.querySelectorAll("[data-copy]").forEach(function (b) {
    b.addEventListener("click", function () {
      var t = document.getElementById(b.getAttribute("data-copy"));
      if (!navigator.clipboard || !t) return;
      var label = b.lastChild && b.lastChild.nodeType === 3 ? b.lastChild : null;  // keep the icon, change only the text
      navigator.clipboard.writeText(t.textContent).then(function () {
        if (label) { label.nodeValue = "Copied"; setTimeout(function () { label.nodeValue = "Copy"; }, 1500); } else { b.textContent = "Copied"; setTimeout(function () { b.textContent = "Copy"; }, 1500); }
      });
    });
  });
  // YAML code blocks: colour keys, values and comments (the text stays exactly as copied)
  function esc(x) { return x.replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;"); }
  document.querySelectorAll('pre[data-lang="yaml"]').forEach(function (pre) {
    pre.innerHTML = pre.textContent.split("\n").map(function (line) {
      var hash = line.search(/(^|\s)#/), code = hash >= 0 ? line.slice(0, hash) : line, note = hash >= 0 ? line.slice(hash) : "";
      var m = code.match(/^(\s*-?\s*)([\w.\/-]+)(:)(.*)$/), out;
      if (m) {
        var v = m[4].trim(), cls = /^["']/.test(v) ? "ys" : /^-?\d+(\.\d+)?\w*$|^(true|false|null)$/.test(v) ? "yn" : "";
        out = esc(m[1]) + '<span class="yk">' + esc(m[2]) + "</span>" + m[3] + (cls ? m[4].replace(v, "") .replace(/\s+$/, "") + ' <span class="' + cls + '">' + esc(v) + "</span>" : esc(m[4]));
      } else out = esc(code);
      return out + (note ? '<span class="yc">' + esc(note) + "</span>" : "");
    }).join("\n");
  });
})();
