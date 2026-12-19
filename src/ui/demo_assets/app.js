"use strict";

// Tabs: roving tabindex, arrow keys, Home and End.
(function () {
  const tabs = Array.from(document.querySelectorAll('[role="tab"]'));
  function select(tab, focus) {
    tabs.forEach(function (t) {
      const on = t === tab;
      t.setAttribute("aria-selected", on ? "true" : "false");
      t.tabIndex = on ? 0 : -1;
      document.getElementById(t.getAttribute("aria-controls")).hidden = !on;
    });
    document.dispatchEvent(new CustomEvent("tabshown", {detail: tabs.indexOf(tab)}));
    if (focus) tab.focus();
    tab.scrollIntoView({block: "nearest", inline: "nearest"});
  }
  tabs.forEach(function (tab, i) {
    tab.addEventListener("click", function () { select(tab, false); });
    tab.addEventListener("keydown", function (event) {
      const next = {ArrowRight: (i + 1) % tabs.length, ArrowLeft: (i + tabs.length - 1) % tabs.length,
                    Home: 0, End: tabs.length - 1}[event.key];
      if (next === undefined) return;
      event.preventDefault();
      select(tabs[next], true);
    });
  });
  select(tabs[0], false);
})();

// Agent strip: one shared log panel, one agent open at a time.
(function () {
  const buttons = Array.from(document.querySelectorAll(".log-toggle"));
  const panel = document.getElementById("agent-log");
  const logs = Array.from(panel.querySelectorAll(".log"));
  const grid = document.querySelector(".agents");
  const phone = window.matchMedia("(max-width: 700px)");
  let open = null;
  // On a phone the log sits directly under the pressed agent's box; otherwise below the whole strip.
  function place() {
    if (phone.matches && open !== null) buttons[open].closest(".agent").after(panel);
    else grid.after(panel);
  }
  function show(index) {
    open = index;
    place();
    panel.hidden = index === null;
    logs.forEach(function (log) { log.hidden = Number(log.dataset.agent) !== index; });
    buttons.forEach(function (button) {
      const on = Number(button.dataset.agent) === index;
      button.setAttribute("aria-expanded", on ? "true" : "false");
      button.classList.toggle("open", on);
      button.textContent = on ? "Hide log ▴" : "What it did ▾";
    });
  }
  buttons.forEach(function (button) {
    button.addEventListener("click", function () {
      const index = Number(button.dataset.agent);
      show(open === index ? null : index);
    });
  });
  phone.addEventListener("change", place);
  show(null);
})();

// Model diagram: the page for the visitor's theme, loaded when the tab is first opened, switched if the theme changes.
(function () {
  const frame = document.querySelector("iframe.diagram");
  if (!frame) return;
  const dark = window.matchMedia("(prefers-color-scheme: dark)");
  let wanted = false;
  function load() {
    if (!wanted) return;
    const src = dark.matches ? frame.dataset.dark : frame.dataset.light;
    if (frame.getAttribute("src") !== src) frame.setAttribute("src", src);
  }
  document.addEventListener("tabshown", function (event) {
    if (event.detail === 2) { wanted = true; load(); }
  });
  dark.addEventListener("change", load);
})();

// Charts: Plotly's script loads when the Analysis tab is first opened, then every chart is drawn from its own file.
(function () {
  const slots = Array.from(document.querySelectorAll(".chart[data-src]"));
  const failure = document.getElementById("charts-error");
  const dark = window.matchMedia("(prefers-color-scheme: dark)");
  const config = {responsive: true, displaylogo: false, displayModeBar: "hover"};
  let loading = false, ready = false;
  function colour(name) { return getComputedStyle(document.documentElement).getPropertyValue(name).trim(); }
  // Only what the theme and the page need: transparent background, the page's text and grid colours, the base map.
  function themed(layout, data) {
    const update = {"paper_bgcolor": "rgba(0,0,0,0)", "plot_bgcolor": "rgba(0,0,0,0)", "font.color": colour("--text")};
    Object.keys(layout).filter(function (key) { return /^[xy]axis\d*$/.test(key); }).forEach(function (key) {
      ["gridcolor", "zerolinecolor", "linecolor"].forEach(function (part) { update[key + "." + part] = colour("--border"); });
    });
    if (data.some(function (trace) { return trace.type === "scattermap"; }))
      update["map.style"] = dark.matches ? "carto-darkmatter" : "carto-positron";
    return update;
  }
  function restyle() {
    slots.forEach(function (slot) {
      if (slot.data) Plotly.relayout(slot, themed(slot.layout, slot.data));
    });
  }
  function draw(slot) {
    fetch(slot.dataset.src).then(function (response) {
      if (!response.ok) throw new Error(response.status);
      return response.json();
    }).then(function (figure) {
      const layout = Object.assign({}, figure.layout, {autosize: true});
      delete layout.width;  // the saved width is fixed; the page decides
      slot.textContent = "";
      return Plotly.newPlot(slot, figure.data, layout, config).then(function () {
        return Plotly.relayout(slot, themed(slot.layout, slot.data));
      });
    }).catch(function () { slot.textContent = "This chart is unavailable."; });
  }
  function fail() {
    slots.forEach(function (slot) { slot.textContent = ""; });
    failure.hidden = false;
  }
  function start() {
    if (loading || !slots.length) return;
    loading = true;
    const script = document.createElement("script");
    script.src = "plotly.min.js";
    script.onload = function () {
      if (!window.Plotly) return fail();
      ready = true;
      slots.forEach(draw);
    };
    script.onerror = fail;
    document.head.appendChild(script);
  }
  document.addEventListener("tabshown", function (event) {
    if (event.detail !== 4) return;
    if (!ready) return start();
    // The window may have been resized while the tab was hidden.
    slots.forEach(function (slot) { if (slot.data) Plotly.Plots.resize(slot); });
  });
  dark.addEventListener("change", function () { if (ready) restyle(); });
})();
