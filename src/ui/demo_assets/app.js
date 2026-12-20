"use strict";

// The number of the tab whose panel holds an element.
function panelNumber(element) {
  return Number(element.closest('[role="tabpanel"]').id.replace("panel-", ""));
}

// Cards as tabs: roving tabindex, arrow keys, Home and End.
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
})();

// Model diagram: the page for the visitor's theme, loaded when its panel is first opened, switched if the theme changes.
(function () {
  const frame = document.querySelector("iframe.diagram");
  if (!frame) return;
  const dark = window.matchMedia("(prefers-color-scheme: dark)");
  const mine = panelNumber(frame);
  let wanted = false;
  function load() {
    if (!wanted) return;
    const src = dark.matches ? frame.dataset.dark : frame.dataset.light;
    if (frame.getAttribute("src") !== src) frame.setAttribute("src", src);
  }
  document.addEventListener("tabshown", function (event) {
    if (event.detail === mine) { wanted = true; load(); }
  });
  dark.addEventListener("change", load);
})();

// Charts: Plotly's script loads when the Plotter panel is first shown (at once, if the page opens on it), then every chart is drawn from its own file.
(function () {
  const slots = Array.from(document.querySelectorAll(".chart[data-src]"));
  if (!slots.length) return;
  const panel = slots[0].closest('[role="tabpanel"]');
  const mine = panelNumber(panel);
  const failure = document.getElementById("charts-error");
  const dark = window.matchMedia("(prefers-color-scheme: dark)");
  const config = {responsive: true, displaylogo: false, displayModeBar: "hover"};
  let loading = false, ready = false;
  function colour(name) { return getComputedStyle(document.documentElement).getPropertyValue(name).trim(); }
  // Only what the theme and the page need: transparent background, the page's text and grid colours.
  function themed(layout) {
    const update = {"paper_bgcolor": "rgba(0,0,0,0)", "plot_bgcolor": "rgba(0,0,0,0)", "font.color": colour("--text")};
    Object.keys(layout).filter(function (key) { return /^[xy]axis\d*$/.test(key); }).forEach(function (key) {
      ["gridcolor", "zerolinecolor", "linecolor"].forEach(function (part) { update[key + "." + part] = colour("--border"); });
    });
    return update;
  }
  function restyle() {
    slots.forEach(function (slot) {
      if (slot.data) Plotly.relayout(slot, themed(slot.layout));
    });
  }
  function draw(slot) {
    fetch(slot.dataset.src).then(function (response) {
      if (!response.ok) throw new Error(response.status);
      return response.json();
    }).then(function (figure) {
      const layout = Object.assign({}, figure.layout, {autosize: true});
      delete layout.width;  // the saved width is fixed; the page decides
      if (!layout.height) layout.height = 450;  // without one the chart takes its box's height
      slot.textContent = "";
      return Plotly.newPlot(slot, figure.data, layout, config).then(function () {
        return Plotly.relayout(slot, themed(slot.layout));
      });
    }).catch(function () { slot.textContent = "This chart is unavailable."; });
  }
  function fail() {
    slots.forEach(function (slot) { slot.textContent = ""; });
    failure.hidden = false;
  }
  function start() {
    if (loading) return;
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
    if (event.detail !== mine) return;
    if (!ready) return start();
    // The window may have been resized while the tab was hidden.
    slots.forEach(function (slot) { if (slot.data) Plotly.Plots.resize(slot); });
  });
  dark.addEventListener("change", function () { if (ready) restyle(); });
  if (!panel.hidden) start();  // the page opens on this panel: no click, no event
})();

// Show more / show less.
document.querySelectorAll(".more-btn").forEach(function (button) {
  const box = button.closest(".peek");
  button.addEventListener("click", function () {
    const open = box.classList.toggle("open");
    button.setAttribute("aria-expanded", open ? "true" : "false");
    button.textContent = open ? "show less" : "… show more";
  });
});
