"use strict";

// The page's behaviour, for the exported page (root: the document) and for the app (root: a shadow root).
// root holds one <main>, filled by the server (export) or by update() (app).
// options.read(name): a Promise of the text of a chart or diagram file. options.plotly(): a Promise of Plotly.
// The app also gives options.dark() (the theme it shows; otherwise the system's) and options.remove(name).
// Called again with the same root, it keeps the page as it is and takes the new options.
function factflow(root, options) {
  if (root.factflow) {
    root.factflow.options = options;
    return root.factflow;
  }
  const page = {options: options};
  const container = root.querySelector("main");
  const system = window.matchMedia("(prefers-color-scheme: dark)");
  function isDark() { return page.options.dark ? page.options.dark() : system.matches; }
  let wasDark = isDark();
  let removedAt = null;  // where the × just used was, for the focus
  const listening = new AbortController();
  const config = {responsive: true, displaylogo: false, displayModeBar: "hover"};
  const inert = document.implementation.createHTMLDocument("");
  // What the server last rendered. Updates are compared with this, never with the page on screen.
  let source = inert.importNode(container, true);
  let chosen = null;  // the card the visitor picked; until then the page follows the run
  let shown = null;
  let library = null, plotly = null, copied = null, watching = null;
  const started = new WeakSet();   // chart slots being drawn or drawn
  const diagrams = new WeakMap();  // diagram frame: what it holds
  const scrolledUp = new WeakSet();  // live logs the visitor is reading further up

  // ---- Cards as tabs ----

  // Only cards that can be opened are buttons.
  function tabs() { return Array.from(container.querySelectorAll('button[role="tab"]')); }

  function show() {
    const flow = container.querySelector(".flow");
    if (!flow) return;
    const open = tabs();
    if (!open.some(function (tab) { return tab.id === "tab-" + chosen; })) chosen = null;
    const view = chosen === null ? flow.dataset.follow : chosen;
    open.forEach(function (tab) {
      const on = tab.id === "tab-" + view;
      tab.setAttribute("aria-selected", on ? "true" : "false");
      tab.tabIndex = on ? 0 : -1;
    });
    if (open.length && !open.some(function (tab) { return tab.tabIndex === 0; })) open[0].tabIndex = 0;
    container.querySelectorAll('[role="tabpanel"]').forEach(function (panel) {
      panel.hidden = panel.id !== "panel-" + view;
    });
    const panel = container.querySelector("#panel-" + (view || "none"));
    const moved = view !== shown;
    shown = view;
    if (!panel) return;
    panel.querySelectorAll("iframe.diagram").forEach(diagram);
    panel.querySelectorAll(".chart[data-src]").forEach(function (slot) {
      if (!started.has(slot)) draw(slot);
      // The window may have been resized while the section was hidden.
      else if (moved && slot.data) library.Plots.resize(slot);
    });
    panel.querySelectorAll("pre.log").forEach(function (log) {
      if (!scrolledUp.has(log)) log.scrollTop = log.scrollHeight;
    });
  }

  // A live log keeps its newest line in view until the visitor scrolls up in it.
  root.addEventListener("scroll", function (event) {
    const log = event.target;
    if (!log.matches || !log.matches("pre.log")) return;
    if (log.scrollHeight - log.scrollTop - log.clientHeight < 4) scrolledUp.delete(log);
    else scrolledUp.add(log);
  }, {capture: true, signal: listening.signal});

  function select(tab) {
    // The working card stands for the run itself: opening it follows the run again.
    chosen = tab.closest(".node").classList.contains("working") ? null : tab.id.replace("tab-", "");
    show();
  }

  root.addEventListener("click", function (event) {
    const tab = event.target.closest('button[role="tab"]');
    if (tab) select(tab);
    const remove = event.target.closest("[data-remove]");
    if (remove && page.options.remove) {
      removedAt = Array.from(container.querySelectorAll("[data-remove]")).indexOf(remove);
      page.options.remove(remove.dataset.remove);
    }
    const more = event.target.closest(".more-btn");
    if (more) {
      const open = more.closest(".peek").classList.toggle("open");
      more.setAttribute("aria-expanded", open ? "true" : "false");
      more.textContent = open ? "show less" : "… show more";
    }
  }, {signal: listening.signal});

  // Arrow keys, Home and End move between the cards that can be opened.
  root.addEventListener("keydown", function (event) {
    const tab = event.target.closest('button[role="tab"]');
    if (!tab) return;
    const all = tabs(), i = all.indexOf(tab);
    const next = {ArrowRight: (i + 1) % all.length, ArrowLeft: (i + all.length - 1) % all.length,
                  Home: 0, End: all.length - 1}[event.key];
    if (next === undefined) return;
    event.preventDefault();
    select(all[next]);
    all[next].focus();
  }, {signal: listening.signal});

  // ---- Model diagram: the page for the visitor's theme, loaded when its section is first opened ----

  function diagram(frame) {
    const name = isDark() ? frame.dataset.dark : frame.dataset.light;
    const wanted = name + " " + frame.dataset.v;
    if (diagrams.get(frame) === wanted) return;
    diagrams.set(frame, wanted);
    page.options.read(name).then(function (html) {
      if (diagrams.get(frame) === wanted) frame.srcdoc = html;
    }).catch(function () { diagrams.delete(frame); });
  }

  // ---- Charts: Plotly loads when a chart is first on screen ----

  // Resolved by the browser: in the app a variable holds both themes' colours.
  function colour(name) {
    const probe = container.parentNode.appendChild(document.createElement("i"));
    probe.style.color = "var(" + name + ")";
    const value = getComputedStyle(probe).color;
    probe.remove();
    return value;
  }

  // A size of the style sheet's text scale, in pixels.
  function textSize(name) { return parseFloat(getComputedStyle(container).getPropertyValue(name)) * 16; }

  // Sizes a figure sets itself are put on the page's scale: body for the titles of the chart and its axes, else small.
  function resize(node, path) {
    Object.keys(node).forEach(function (key) {
      const value = node[key], at = path + "." + key;
      if (key === "template" || !value || typeof value !== "object") return;
      if (/font$/.test(key) && value.size !== undefined) {
        value.size = textSize(/(^|axis\d*\.|layout\.)title\.font$/.test(at) ? "--body" : "--small");
      } else if (!Array.isArray(value) || typeof value[0] === "object") resize(value, at);
    });
  }

  // Only what the theme and the page need: transparent background, the page's text and grid colours.
  function themed(layout) {
    const update = {"paper_bgcolor": "rgba(0,0,0,0)", "plot_bgcolor": "rgba(0,0,0,0)", "font.color": colour("--text"),
      "font.size": textSize("--small"), "legend.font.size": textSize("--small"),
      "legend.title.font.size": textSize("--small"), "title.font.size": textSize("--body")};
    Object.keys(layout).filter(function (key) { return /^[xy]axis\d*$/.test(key); }).forEach(function (key) {
      update[key + ".title.font.size"] = textSize("--body");
      ["gridcolor", "zerolinecolor", "linecolor"].forEach(function (part) { update[key + "." + part] = colour("--border"); });
    });
    return update;
  }

  // Plotly and its map library put their style sheets in the document, which a shadow root does not see.
  function copyStyles() {
    if (root === document) return;
    const css = Array.from(document.querySelectorAll("style[id]"))
      .filter(function (style) { return /^plotly|^[0-9a-f]{64}$/.test(style.id) && style.sheet; })
      .map(function (style) {
        return Array.from(style.sheet.cssRules).map(function (rule) { return rule.cssText; }).join("\n");
      }).join("\n");
    if (!copied) {
      copied = root.appendChild(document.createElement("style"));
      copied.dataset.copied = "plotly";
      watching = new MutationObserver(copyStyles);
      watching.observe(document.head, {childList: true});
    }
    if (copied.textContent !== css) copied.textContent = css;
  }

  function fail() {
    container.querySelectorAll(".chart[data-src]").forEach(function (slot) { slot.textContent = ""; });
    const failure = container.querySelector("#charts-error");
    if (failure) failure.hidden = false;
  }

  function draw(slot) {
    started.add(slot);
    plotly = plotly || page.options.plotly();
    plotly.then(function (Plotly) {
      library = Plotly;
      return page.options.read(slot.dataset.src).then(function (text) {
        const figure = JSON.parse(text);
        resize(figure.data, "data");
        resize(figure.layout || {}, "layout");
        const layout = Object.assign({}, figure.layout, {autosize: true});
        delete layout.width;  // the saved width is fixed; the page decides
        if (!layout.height) layout.height = 450;  // without one the chart takes its box's height
        slot.style.height = layout.height + "px";  // kept when the window changes size and Plotly asks the box
        copyStyles();
        slot.textContent = "";
        function plot() { return Plotly.newPlot(slot, figure.data, layout, config); }
        return plot().catch(function (error) {
          // A map's background comes from the internet: without it the chart is drawn on a plain one.
          const maps = Object.keys(layout).filter(function (key) { return /^map\d*$/.test(key); });
          if (!maps.length) throw error;
          maps.forEach(function (key) { layout[key] = Object.assign({}, layout[key], {style: "white-bg"}); });
          Plotly.purge(slot);
          return plot();
        }).then(function () {
          copyStyles();
          return Plotly.relayout(slot, themed(slot.layout));
        }).then(copyStyles);
      }).catch(function () { slot.textContent = "This chart is unavailable."; });
    }, fail);
  }

  function retheme() {
    if (isDark() === wasDark) return;
    wasDark = !wasDark;
    container.querySelectorAll(".chart[data-src]").forEach(function (slot) {
      if (slot.data) library.relayout(slot, themed(slot.layout));
    });
    container.querySelectorAll("iframe.diagram").forEach(function (frame) {
      if (diagrams.has(frame)) diagram(frame);
    });
  }
  system.addEventListener("change", retheme, {signal: listening.signal});

  // ---- Updates: change only what the server rendered differently ----

  // Which old node each new node continues. Order is kept, so no node on screen is ever moved.
  function align(old, next) {
    function key(node) {
      return node.nodeType === 1 ? node.tagName + "|" + (node.dataset.part || node.dataset.key || "") : "#" + node.nodeType;
    }
    function score(a, b) {
      if (key(a) !== key(b)) return 0;
      return (a.nodeType === 1 ? 100 : 1) * (a.isEqualNode(b) ? 2 : 1);
    }
    const best = Array.from({length: old.length + 1}, function () { return new Array(next.length + 1).fill(0); });
    for (let i = old.length - 1; i >= 0; i--) {
      for (let j = next.length - 1; j >= 0; j--) {
        const s = score(old[i], next[j]);
        best[i][j] = Math.max(best[i + 1][j], best[i][j + 1], s ? s + best[i + 1][j + 1] : 0);
      }
    }
    const match = new Array(next.length).fill(-1);
    for (let i = 0, j = 0; i < old.length && j < next.length;) {
      const s = score(old[i], next[j]);
      if (s && best[i][j] === s + best[i + 1][j + 1]) match[j++] = i++;
      else if (best[i][j] === best[i + 1][j]) i++;
      else j++;
    }
    return match;
  }

  // Charts that leave the page are released: a map holds a graphics context.
  function release(node) {
    if (node.nodeType !== 1) return;
    const drawn = Array.from(node.querySelectorAll(".js-plotly-plot"));
    if (node.classList.contains("js-plotly-plot")) drawn.push(node);
    drawn.forEach(function (slot) { library.purge(slot); });
  }

  // live matches old node for node, apart from what this script or the visitor changed.
  function morph(live, old, next) {
    const was = Array.from(old.childNodes), now = Array.from(next.childNodes), nodes = Array.from(live.childNodes);
    const match = nodes.length === was.length ? align(was, now) : now.map(function () { return -1; });
    const kept = new Set(match);
    nodes.forEach(function (node, i) {
      if (!kept.has(i)) { release(node); node.remove(); }
    });
    let at = live.firstChild;
    now.forEach(function (node, j) {
      if (match[j] < 0) live.insertBefore(document.importNode(node, true), at);
      else at = patch(nodes[match[j]], was[match[j]], node).nextSibling;
    });
  }

  function patch(live, old, next) {
    if (old.isEqualNode(next)) return live;
    if (live.nodeType !== 1) {
      live.nodeValue = next.nodeValue;
      return live;
    }
    // A chart or diagram is drawn into its element: it is kept while its data is the same, replaced when not.
    if (next.hasAttribute("data-v") && old.getAttribute("data-v") !== next.getAttribute("data-v")) {
      const fresh = document.importNode(next, true);
      release(live);
      live.replaceWith(fresh);
      return fresh;
    }
    new Set(old.getAttributeNames().concat(next.getAttributeNames())).forEach(function (name) {
      const before = old.getAttribute(name), after = next.getAttribute(name);
      if (before === after) return;
      if (name === "class") {  // keep classes the script added, such as "open"
        old.classList.forEach(function (c) { if (!next.classList.contains(c)) live.classList.remove(c); });
        next.classList.forEach(function (c) { if (!old.classList.contains(c)) live.classList.add(c); });
      } else if (after === null) live.removeAttribute(name);
      else live.setAttribute(name, after);
    });
    if (!next.hasAttribute("data-v")) morph(live, old, next);
    return live;
  }

  function ended(flow) { return flow.dataset.page === "complete" || flow.dataset.page === "failed"; }

  // html: the newly rendered parts, as they stand inside <main>.
  page.update = function (html) {
    const template = document.createElement("template");
    template.innerHTML = html;
    const next = template.content;
    const was = source.querySelector(".flow"), now = next.querySelector(".flow");
    // Another run: nothing of the last one is kept.
    if (was && now && ((ended(was) && !ended(now)) || (was.dataset.run && now.dataset.run && was.dataset.run !== now.dataset.run))) {
      release(container);
      container.textContent = "";
      source = inert.createElement("main");
      chosen = shown = null;
    }
    morph(container, source, next);
    source = next;
    if (removedAt !== null) {
      // The × that had the focus has gone with its file: the next one takes it.
      const left = container.querySelectorAll("[data-remove]");
      if (left.length && !(root.activeElement && root.activeElement.isConnected && root.activeElement !== document.body)) {
        left[Math.min(removedAt, left.length - 1)].focus();
      }
      removedAt = null;
    }
    show();
    tick();
  };

  // ---- The working agent's seconds ----

  function tick() {
    container.querySelectorAll(".secs[data-since]").forEach(function (element) {
      const seconds = String(Math.max(0, Math.floor((Date.now() - Date.parse(element.dataset.since)) / 1000)));
      if (element.textContent !== seconds) element.firstChild.nodeValue = seconds;
    });
  }
  // The app's theme menu changes no media query, so the shown theme is looked at with the clock.
  const clock = setInterval(function () { tick(); retheme(); }, 250);

  page.destroy = function () {
    clearInterval(clock);
    listening.abort();
    if (watching) watching.disconnect();
    if (copied) copied.remove();
    release(container);
    delete root.factflow;
  };

  root.factflow = page;
  show();
  return page;
}

// The exported page: charts and diagrams are files beside it, or, in a page saved as one file, held in it.
if (document.querySelector("main[data-export]")) {
  const held = document.getElementById("ff-files");
  const files = held && JSON.parse(held.textContent);
  factflow(document, {
    read: function (name) {
      if (files) return name in files ? Promise.resolve(files[name]) : Promise.reject(new Error(name));
      return fetch(name).then(function (response) {
        if (!response.ok) throw new Error(response.status);
        return response.text();
      });
    },
    plotly: function () {
      if (window.Plotly) return Promise.resolve(window.Plotly);
      return new Promise(function (resolve, reject) {
        const script = document.createElement("script");
        script.src = "plotly.min.js";
        script.onload = function () { if (window.Plotly) resolve(window.Plotly); else reject(); };
        script.onerror = reject;
        document.head.appendChild(script);
      });
    },
  });
}
