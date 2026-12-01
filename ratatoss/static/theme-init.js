// Applies the saved theme before the page paints. Light is the default; dark is
// the black–orange theme from #95. Loaded synchronously in <head> because the CSP
// allows only same-origin scripts, not inline ones.
(function () {
  "use strict";

  var KEY = "ratatoss-theme";
  var COLORS = { light: "#f6f5f2", dark: "#0e1014" };

  function stored() {
    try {
      return localStorage.getItem(KEY);
    } catch (error) {
      return null;
    }
  }

  function apply(theme) {
    var chosen = theme === "dark" ? "dark" : "light";
    document.documentElement.classList.toggle("rt-transfer-light", chosen === "light");
    var meta = document.querySelector('meta[name="theme-color"]');
    if (meta) meta.setAttribute("content", COLORS[chosen]);
    return chosen;
  }

  window.RatatossTheme = {
    current: function () {
      return document.documentElement.classList.contains("rt-transfer-light") ? "light" : "dark";
    },
    set: function (theme) {
      var chosen = apply(theme);
      try {
        localStorage.setItem(KEY, chosen);
      } catch (error) {
        // Private browsing can refuse storage; the theme still applies for this page.
      }
      return chosen;
    },
  };

  apply(stored());
}());
