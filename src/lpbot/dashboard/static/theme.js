// Runs before first paint (classic script, not deferred) so a stored theme never flashes the other palette, and so
// <html lang> is right from the start. Language: a stored choice ("zh" / "en"), else the browser language (zh* →
// Chinese, anything else → English). app.js reads <html lang> and does the rest (js/i18n.js).
(function () {
  "use strict";
  var root = document.documentElement;
  var lang = null;
  try {
    var stored = window.localStorage.getItem("lpbot-theme");
    if (stored === "light" || stored === "dark") root.dataset.theme = stored;
    lang = window.localStorage.getItem("lpbot-lang");
  } catch (error) {
    // Storage may be blocked (private mode); the page then follows the system setting and the browser language.
  }
  if (lang !== "zh" && lang !== "en") {
    var browser = (window.navigator && (window.navigator.language || (window.navigator.languages || [])[0])) || "";
    lang = /^zh/i.test(browser) ? "zh" : "en";
  }
  root.setAttribute("lang", lang === "zh" ? "zh-CN" : "en");
})();
