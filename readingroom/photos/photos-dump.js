// Every Photos item's id, time, location, filename and favourite, in one bulk read per property (~6 s for tens of thousands).
// `lt` is the wall clock Photos shows ("YYYY-MM-DDTHH:MM:SS", no zone): JXA reads AppleScript's zone-less date in
// this Mac's zone, so the LOCAL getters give back exactly what Photos displays, whatever zone the Mac is in today.
// `t` (UTC ISO) is kept for older readers.
function run(){
  const P = Application('Photos');
  const items = P.mediaItems;
  const t0 = Date.now();
  const pad = n => (n < 10 ? '0' : '') + n;
  const wall = d => d.getFullYear() + '-' + pad(d.getMonth() + 1) + '-' + pad(d.getDate()) + 'T' +
                    pad(d.getHours()) + ':' + pad(d.getMinutes()) + ':' + pad(d.getSeconds());
  const ids = items.id();
  const dates = items.date();
  const locs = items.location();
  const names = items.filename();
  const favs = items.favorite();
  const out = ids.map((id, i) => ({id, t: dates[i] ? dates[i].toISOString() : null,
                                   lt: dates[i] ? wall(dates[i]) : null, loc: locs[i], f: names[i], fav: favs[i]}));
  return JSON.stringify({ms: Date.now() - t0, items: out});
}
