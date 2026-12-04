/* Bambu Monitor — live video in its own tab. Streams only while the tab is visible and tries again by itself. */
(function () {
  "use strict";
  const {stream, status} = document.body.dataset;
  const img = document.querySelector("img"), msg = document.querySelector("p");
  function say(text) {
    msg.textContent = text;
    msg.hidden = !text;
    img.hidden = !!text;
  }
  function start() {
    say("Loading live video…");
    img.src = `${stream}?t=${Date.now()}`;
  }
  img.addEventListener("load", () => say(""));
  document.addEventListener("visibilitychange", () => {
    if (document.hidden) img.removeAttribute("src"); else start();
  });
  setInterval(async () => {
    if (document.hidden) return;
    try {
      const s = await (await fetch(status, {cache: "no-store"})).json();
      if (s.live) { if (!img.getAttribute("src")) start(); return; }
      say(s.text);
      img.src = `${stream}?t=${Date.now()}`;
    } catch (e) { say("Bambu Monitor does not answer right now."); }
  }, 20000);
  start();
})();
