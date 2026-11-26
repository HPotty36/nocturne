/* When an open page should load itself again for a new stamp. scripts/build.py puts this file inside the page's
   script (both pages); tests/js/renew.test.js runs it as it is. Plain ES5.

   saved is what the tab remembers of its last try, "<stamp> <ms>", or nothing. A stamp not tried yet is due at once.
   The same stamp is due again only RETRY ms after the try: the reload may have brought the old page back (a slow
   network gets the copy on the device; right after a deploy the page and version.txt can be out of step), and it
   must neither give up for good nor load itself in circles. */
var RETRY = 120000;
function renewDue(saved, next, now) {
  var parts = String(saved || '').split(' ');
  if (parts[0] !== next) return true;
  var at = Number(parts[1]);
  return !(at >= 0 && now - at < RETRY);  // a mark with no readable time is due
}
