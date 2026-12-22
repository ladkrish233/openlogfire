(function () {
  var form = document.getElementById("logform"), body = document.getElementById("logbody"), live = document.getElementById("log-live"), src = document.getElementById("log-src");
  if (!form) return;
  src.addEventListener("click", function (e) {
    var b = e.target.closest("[data-src]"); if (!b) return;
    document.getElementById("log-source").value = b.getAttribute("data-src"); form.submit();
  });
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
})();
