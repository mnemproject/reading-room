// Light / Dark / System. Loaded in <head> without defer, so the chosen theme is on <html> before the first
// paint (no flash, also on the 30-second re-read). The choice lives in this browser's localStorage only; if
// storage is blocked the console follows the system setting, which the CSS does on its own.
(function () {
  "use strict";
  var KEY = "archivist-theme", root = document.documentElement;
  function read() {
    try { var v = localStorage.getItem(KEY); return v === "light" || v === "dark" ? v : "system"; }
    catch (err) { return "system"; }
  }
  function apply(v) {
    if (v === "light" || v === "dark") root.setAttribute("data-theme", v);
    else root.removeAttribute("data-theme");
  }
  apply(read());

  function build() {
    var header = document.querySelector("header");
    if (!header || header.querySelector(".theme")) return;
    var box = document.createElement("span");
    box.className = "theme";
    box.setAttribute("role", "group");
    box.setAttribute("aria-label", "Theme");
    var buttons = [["light", "Light"], ["dark", "Dark"], ["system", "System"]].map(function (o) {
      var b = document.createElement("button");
      b.type = "button";
      b.value = o[0];
      b.textContent = o[1];
      b.addEventListener("click", function () {
        try { if (o[0] === "system") localStorage.removeItem(KEY); else localStorage.setItem(KEY, o[0]); }
        catch (err) { /* not kept; still applies to this page */ }
        apply(o[0]); mark(o[0]);
      });
      box.appendChild(b);
      return b;
    });
    function mark(v) {
      buttons.forEach(function (b) { b.setAttribute("aria-pressed", b.value === v ? "true" : "false"); });
    }
    mark(root.getAttribute("data-theme") || "system");
    var read_ = header.querySelector(".read");
    header.insertBefore(box, read_ || null);
    // another console tab changed it
    window.addEventListener("storage", function (ev) {
      if (ev.key === KEY || ev.key === null) { var v = read(); apply(v); mark(v); }
    });
  }
  if (document.readyState === "loading") document.addEventListener("DOMContentLoaded", build);
  else build();
})();
