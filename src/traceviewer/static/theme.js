/* Theme: "light" or "dark" is remembered in this browser; "" follows the system. Loaded in <head> so there is no flash. */
(function () {
  var root = document.documentElement, KEY = "olf.theme", fixed = root.getAttribute("data-theme");  // ?theme= from the server wins
  function saved() { try { return localStorage.getItem(KEY) || ""; } catch (e) { return ""; } }
  function apply(v) { if (v === "light" || v === "dark") root.setAttribute("data-theme", v); else if (!fixed) root.removeAttribute("data-theme"); }
  if (!fixed) apply(saved());
  document.addEventListener("DOMContentLoaded", function () {
    var buttons = document.querySelectorAll("[data-set-theme]"), name = document.getElementById("theme-name");
    function mark() {
      var v = saved();
      Array.prototype.forEach.call(buttons, function (b) { b.setAttribute("aria-pressed", String(b.getAttribute("data-set-theme") === v)); });
      if (name) name.textContent = v === "light" ? "Light" : v === "dark" ? "Dark" : "System";
    }
    Array.prototype.forEach.call(buttons, function (b) {
      b.addEventListener("click", function () {
        var v = b.getAttribute("data-set-theme");
        try { if (v) localStorage.setItem(KEY, v); else localStorage.removeItem(KEY); } catch (e) {}
        apply(v); mark();
      });
    });
    mark();
  });
})();
