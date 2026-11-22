// Refreshes the live part of the incident page. Without this script the page works as before, just not refreshed.
(function () {
  var box = document.getElementById("live");
  if (!box || box.dataset.open !== "1") return;
  var seconds = Math.max(10, parseInt(box.dataset.interval || "20", 10));
  var last = box.innerHTML;
  function busy() {
    var a = document.activeElement;
    return (a && a !== document.body && box.contains(a) && /^(INPUT|TEXTAREA|SELECT|BUTTON)$/.test(a.tagName)) ||
      String(window.getSelection && window.getSelection()).length > 0;
  }
  function open() { return Array.prototype.map.call(box.querySelectorAll("details"), function (d) { return d.id + ":" + d.open; }); }
  function tick() {
    if (document.hidden || busy()) return;
    fetch(box.dataset.src, { headers: { Accept: "text/html" }, credentials: "same-origin", cache: "no-store" })
      .then(function (r) { return r.ok ? r.text() : null; })
      .then(function (html) {
        if (!html || html === last || busy()) return;
        var state = open();
        box.innerHTML = html;
        last = html;
        Array.prototype.forEach.call(box.querySelectorAll("details"), function (d) {
          var was = state.indexOf(d.id + ":true") >= 0, wasClosed = state.indexOf(d.id + ":false") >= 0;
          if (d.id && was) d.open = true; else if (d.id && wasClosed) d.open = false;
        });
        if (box.querySelector(".tone-ok")) clearInterval(timer); // resolved: nothing more to watch
      })
      .catch(function () {});
  }
  var timer = setInterval(tick, seconds * 1000);
})();
