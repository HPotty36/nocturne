/* When an open page should load itself again for a new stamp. scripts/build.py puts this file inside the page's
   script (both pages); tests/js/renew.test.js runs it as it is. Plain ES5.

   The tab remembers its last try as a mark, "<stamp> <ms>". The reload may have brought the old page back (a slow
   network gets the copy on the device; right after a deploy the page and version.txt can be out of step, even
   swapping back and forth), and the page must neither give up for good nor load itself in circles:
   - no try at all within GAP ms of the last one, whatever the stamp;
   - the same stamp again only RETRY ms after it was tried;
   - a mark whose time cannot be used (none, not a number, in the future after a clock change) holds nothing back. */
var GAP = 30000;
var RETRY = 120000;
function renewDue(mark, next, now) {
  var parts = String(mark || '').split(' ');
  var age = now - Number(parts[1]);
  if (!(age >= 0)) return true;
  if (age < GAP) return false;
  return parts[0] !== next || age >= RETRY;
}

/* The mark, from wherever it could be written: sessionStorage (read() may throw where storage is blocked) or, where
   only reading works or nothing does, the history step's state. With one in each (storage took writes once and then
   stopped), the later try counts: an old mark in storage must not hide the one just written to the history step. */
function renewMark(read, state) {
  var stored = null;
  try { stored = read(); } catch (e) {}
  var stepped = (state && state.stamp) || null;
  if (!stored || !stepped) return stored || stepped || null;
  var at = function (mark) { return Number(String(mark).split(' ')[1]) || 0; };
  return at(stepped) > at(stored) ? stepped : stored;
}
