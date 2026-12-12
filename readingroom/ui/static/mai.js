// MAI ↔ plancks, as STRINGS. 1 MAI = 10^12 plancks; a float would round (0.1 MAI is exactly 100000000000).
// `toPlancks("2") → "2000000000000"`, `toPlancks("0.5") → "500000000000"`; null when it is not a plain number
// with at most 12 decimal places, or is nothing. Loaded by the browser (window.mai) and by node (the test).
(function (root) {
  'use strict';
  function toPlancks(text) {
    var m = /^(\d+)(?:\.(\d{1,12}))?$/.exec(String(text == null ? '' : text).trim());
    if (!m) return null;
    var plancks = (m[1] + (m[2] || '').padEnd(12, '0')).replace(/^0+(?=\d)/, '');
    return /^0+$/.test(plancks) ? null : plancks;
  }
  var api = { toPlancks: toPlancks };
  if (typeof module !== 'undefined' && module.exports) module.exports = api;
  else root.mai = api;
})(typeof window !== 'undefined' ? window : this);
