// Refreshes the live part of the incident page. Without this script the page works as before, just not refreshed.
(function () {
  var box = document.getElementById("live");
  if (!box || box.dataset.open !== "1") return;
  var offline = document.getElementById("live-offline");
  var seconds = Math.max(10, parseInt(box.dataset.interval || "20", 10));
  var last = box.innerHTML;
  var misses = 0;
  var loading = false; // an older answer must not overwrite a newer one
  function busy() {
    var a = document.activeElement;
    return (a && box.contains(a) && /^(INPUT|TEXTAREA|SELECT|BUTTON)$/.test(a.tagName)) ||
      String(window.getSelection && window.getSelection()).length > 0;
  }
  function each(selector, fn) { Array.prototype.forEach.call(box.querySelectorAll(selector), fn); }
  // What names the focused link or summary, so the same one can get the focus back after the swap.
  function focused() {
    var a = document.activeElement;
    if (!a || !box.contains(a)) return null;
    if (a.tagName === "A") return 'a[href="' + CSS.escape(a.getAttribute("href")) + '"]';
    if (a.tagName === "SUMMARY" && a.parentNode.id) return "#" + CSS.escape(a.parentNode.id) + " > summary";
    return a.id ? "#" + CSS.escape(a.id) : null;
  }
  function swap(html) {
    var open = {};
    each("details[id]", function (d) { open[d.id] = d.open; });
    var focus = focused();
    box.innerHTML = html;
    last = html;
    each("details[id]", function (d) { if (d.id in open) d.open = open[d.id]; });
    var again = focus && box.querySelector(focus);
    if (again) again.focus({ preventScroll: true });
  }
  function tick() {
    if (loading || document.hidden || busy()) return;
    loading = true;
    var stop = new AbortController();
    var timeout = setTimeout(function () { stop.abort(); }, seconds * 1000);
    fetch(box.dataset.src, { headers: { Accept: "text/html" }, credentials: "same-origin", cache: "no-store", signal: stop.signal })
      .then(function (r) { if (!r.ok) throw new Error(r.status); return r.text(); })
      .then(function (html) {
        misses = 0;
        if (offline) offline.hidden = true;
        if (html === last || busy()) return;
        swap(html);
        if (box.querySelector("[data-watch='0']")) clearInterval(timer); // nothing more to watch
      })
      .catch(function () {
        misses += 1;
        if (offline && misses > 1) offline.hidden = false; // one miss is a blip
      })
      .finally(function () { clearTimeout(timeout); loading = false; });
  }
  var timer = setInterval(tick, seconds * 1000);
})();
