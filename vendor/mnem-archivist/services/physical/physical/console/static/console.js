// Re-read the page every 30 s while it is visible, unless the person is typing in a form.
(function () {
  "use strict";
  var EVERY = 30000;
  function busy() {
    var a = document.activeElement;
    return a && (a.tagName === "INPUT" || a.tagName === "TEXTAREA");
  }
  setInterval(function () {
    if (document.visibilityState === "visible" && !busy() && !location.pathname.startsWith("/soon")) {
      var url = new URL(location.href);
      url.searchParams.delete("notice");
      url.searchParams.delete("refresh");
      location.replace(url.toString());
    }
  }, EVERY);
})();
