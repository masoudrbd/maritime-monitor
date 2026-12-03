/* Same contract as masoudbanafsheh.com: data-theme + localStorage "theme". */
(function () {
  "use strict";

  function preferred() {
    try {
      var stored = localStorage.getItem("theme");
      if (stored === "light" || stored === "dark") return stored;
    } catch (e) {}
    return "light";
  }

  function apply(theme) {
    document.documentElement.dataset.theme = theme;
    var meta = document.querySelector('meta[name="theme-color"]');
    if (meta) meta.setAttribute("content", theme === "dark" ? "#070c16" : "#f5f3ee");
    document.querySelectorAll("[data-theme-toggle]").forEach(function (btn) {
      btn.setAttribute("aria-label", theme === "dark" ? "Switch to light theme" : "Switch to dark theme");
    });
  }

  function set(theme) {
    apply(theme);
    try { localStorage.setItem("theme", theme); } catch (e) {}
  }

  var params = new URLSearchParams(location.search);
  if (params.get("theme") === "dark" || params.get("theme") === "light") {
    set(params.get("theme"));
  } else {
    apply(preferred());
  }

  document.addEventListener("click", function (ev) {
    var btn = ev.target.closest && ev.target.closest("[data-theme-toggle]");
    if (!btn) return;
    set((document.documentElement.dataset.theme === "dark") ? "light" : "dark");
  });

  window.MEMTheme = { apply: apply, set: set, preferred: preferred };
})();
