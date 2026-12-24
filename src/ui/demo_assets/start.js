"use strict";

// The demo's "Start the live app" button. Only the exported demo has it and this script.
(function () {
  const APP = "https://factflow.blaym.io/live/";  // the app accepts browsers from this address only
  const EVERY = 3000, GIVE_UP = 5 * 60 * 1000;
  const box = document.getElementById("start");
  const button = box.querySelector("button"), status = box.querySelector('[role="status"]');
  let current = 0;  // the wait that counts: an older one stops at its next step

  // Marked as disabled, not disabled: a disabled button would drop the keyboard's focus.
  function show(busy, label, text) {
    button.setAttribute("aria-disabled", String(busy));
    button.textContent = label;
    status.textContent = text;
  }

  // The answer's status and text; a request that hangs is given up after `limit` milliseconds.
  async function ask(url, options, limit) {
    const stop = new AbortController();
    const timer = setTimeout(function () { stop.abort(); }, limit);
    try {
      const response = await fetch(url, {...options, signal: stop.signal});
      return {status: response.status, text: await response.text()};
    } finally {
      clearTimeout(timer);
    }
  }

  async function ready() {
    try {
      const answer = await ask("/live/_stcore/health", {cache: "no-store"}, 8000);
      return answer.status === 200 && answer.text === "ok";
    } catch {
      return false;
    }
  }

  async function start() {
    if (button.getAttribute("aria-disabled") === "true") return;
    const mine = ++current;
    const end = Date.now() + GIVE_UP;
    show(true, "Start the live app", "Starting the live app. This usually takes about a minute, and then it opens here.");
    // Whatever this answers, the health address decides: the app may be starting for another visitor.
    ask("/api/start", {method: "POST"}, 30000).catch(function () {});
    do {
      await new Promise(function (resolve) { setTimeout(resolve, EVERY); });
      if (mine !== current) return;
      const up = await ready();
      if (mine !== current) return;
      if (up) {
        status.textContent = "The live app is ready. Opening it.";
        location.assign(APP);
        return;
      }
    } while (Date.now() < end);  // asked first, so a tab that slept through the limit still looks once
    show(false, "Try again", "The live app did not start.");
  }

  button.addEventListener("click", start);
  // Back from the app, the browser may restore the page as it was left.
  window.addEventListener("pageshow", function (event) {
    if (!event.persisted) return;
    current++;
    show(false, "Start the live app", "");
  });
  box.hidden = false;
})();
