// The joiner's words for a seat that is being made (archivist #1456's `seat` on the intake poll), pure so it is tested
// under node (module.exports) and used by the page (window.rrSeatWords).
//
// HONESTY RULES. No word from the custodian is shown as "no word", never as "all is well" or "stuck". A slow seat says it is
// still being worked on and that nothing needs doing: it never suggests approving again, sending the request again,
// or pressing anything. Only a state word and a time arrive from the intake; every string here is ours.
(function (root) {
  'use strict';
  var NO_REAPPROVE = 'Nothing needs to be approved again, and a second approval does not make it faster.';

  function ago(since, nowMs) {
    var t = Date.parse(since || '');
    if (isNaN(t) || nowMs == null) return '';
    var m = Math.floor((nowMs - t) / 60000);
    if (m < 1) return ' (just now)';
    if (m < 60) return ' (' + m + ' min ago)';
    var h = Math.floor(m / 60);
    return ' (' + h + ' h ago)';
  }

  // seat: {state, since} | null | undefined   ->   {text, slow}
  function seatWords(seat, nowMs) {
    var state = seat && seat.state;
    if (state === 'approved') {
      return { slow: false, text: 'The custodian approved your seat' + ago(seat.since, nowMs) +
        ' and is finishing it on the chain. This can take a few minutes.' };
    }
    if (state === 'delayed') {
      return { slow: true, text: 'Still working: your seat is taking longer than usual' + ago(seat.since, nowMs) +
        '. Do not approve it again. ' + NO_REAPPROVE + ' Poll again in a few minutes.' };
    }
    if (state === 'resending') {
      return { slow: true, text: 'Still working: the custodian is sending your answer again' + ago(seat.since, nowMs) +
        '. Do not approve it again. ' + NO_REAPPROVE + ' Poll again in a minute.' };
    }
    return { slow: false, text: 'No word from the custodian on this seat yet. Sending your request again does not ' +
      'speed it up. Poll again later.' };
  }

  // WHICH SEAT A WORD IS FOR. A poll's word is stored under the archive and identity the poll answered for, and shown only
  // while that same pair is on screen: choosing another identity hides it, never moves it.
  function key(dep, ident) { return dep + '/' + (ident || ''); }
  function shows(polled, dep, ident) { return !!polled && polled.key === key(dep, ident); }

  var api = { seatWords: seatWords, key: key, shows: shows };
  if (typeof module !== 'undefined' && module.exports) module.exports = api;
  else root.rrSeatWords = api;
})(typeof window !== 'undefined' ? window : this);
