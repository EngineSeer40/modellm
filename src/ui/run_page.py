"""The demo's page inside the app: the shared template, style sheet and script in two Streamlit components."""

import re
from pathlib import Path

import plotly
import streamlit as st
from streamlit.components import v1

from .static_demo import ASSETS, build_context, render

# The header and the question sit above the form, the cards and their sections below it.
_PARTS = {"top": ("header.html.j2", "question.html.j2"), "run": ("cards.html.j2", "sections.html.j2")}
# Where the two meet each other or the form, `main` must not add its own space.
_EDGES = {"top": "main { padding-bottom: 0; }\n.question { margin-bottom: 0; }\n",
          "run": "main { padding-top: 0; }\n"}
# Contains the margins without clipping: a clipping box is moved to a whole pixel, unlike the export's page.
_HOST = ":host { display: flow-root; overflow: visible; }\n"
# The section on screen, told to the page around the component: it shows the app's own part of Inspect.
VIEW_ATTRIBUTE = "data-ff-view"

_MOUNT = """
let library = null;
export default function ({data, parentElement, setTriggerValue}) {
  const page = factflow(parentElement, {
    // The theme Streamlit shows reaches the component as its colour scheme.
    dark: function () { return getComputedStyle(parentElement.host).colorScheme === "dark"; },
    remove: function (name) { setTriggerValue("remove", name); },
    read: function (name) {
      return name in data.files ? Promise.resolve(data.files[name]) : Promise.reject(new Error(name));
    },
    plotly: function () {
      library = library || new Promise(function (resolve, reject) {
        const script = document.createElement("script");
        // Beside the app's own address, wherever that is.
        script.src = new URL("PLOTLY_URL", location.origin + location.pathname.replace(/\\/?$/, "/")).href;
        script.onload = function () { if (window.Plotly) resolve(window.Plotly); else reject(); };
        script.onerror = reject;
        document.head.appendChild(script);
      });
      return library;
    },
  });
  const host = parentElement.host, main = parentElement.querySelector("main");
  if (!page.watcher) {
    const tell = function () {
      const panel = main.querySelector('[role="tabpanel"]:not([hidden])');
      host.setAttribute("VIEW_ATTRIBUTE", panel ? panel.id : "");
    };
    page.watcher = new MutationObserver(tell);
    page.watcher.observe(main, {subtree: true, childList: true, attributes: true, attributeFilter: ["hidden"]});
  }
  if (page.html !== data.html || page.turn !== data.turn) {
    // Another run: nothing the visitor opened in the last one is kept. (The cards see to themselves.)
    if (page.turn !== undefined && page.turn !== data.turn && !main.querySelector(".flow")) page.update("");
    page.turn = data.turn;
    page.html = data.html;
    page.update(data.html);
  }
  // Streamlit also calls this when a newer call overtakes it; the page goes only when its element has gone.
  return function () {
    queueMicrotask(function () {
      if (host.isConnected) return;
      page.watcher.disconnect();
      page.destroy();
    });
  };
}
"""


def _plotly_url() -> str:
    """Plotly is served once, as a file, from the installed package: never inside a message that updates."""
    component = v1.declare_component("plotly", path=Path(plotly.__file__).parent / "package_data")
    return f"component/{component.name}/plotly.min.js"


def palette(selector: str) -> str:
    """The shared page's colours under `selector`, following the colour scheme Streamlit shows, which its menu can
    set against the system's. Taken from the style sheet's dark and light blocks."""
    css = (ASSETS / "style.css").read_text(encoding="utf-8")
    dark, light = (dict(re.findall(r"(--[\w-]+): ([^;]+);", block))
                   for block in re.findall(r":root, :host \{(.*?)\}", css, re.S)[:2])
    values = "".join(f"{name}: light-dark({light.get(name, value)}, {value}); " for name, value in dark.items())
    return f"{selector} {{ {values}}}\n"


def scale() -> str:
    """The style sheet's text scale, for the app's own elements, which are outside the components."""
    css = (ASSETS / "style.css").read_text(encoding="utf-8")
    return ":root {" + re.search(r":root, :host \{(\s*--small.*?)\}", css, re.S)[1] + "}\n"


def _css(name: str) -> str:
    # The app already loads this font under the same name.
    css = re.sub(r"@font-face \{[^}]*\}", "", (ASSETS / "style.css").read_text(encoding="utf-8"))
    return css + _HOST + ":host { color-scheme: inherit; }\n" + palette(":host") + _EDGES[name]


def page_data(state: dict) -> dict:
    """What each component is sent: its HTML, and the chart and diagram files the script reads."""
    context = {**build_context(state), "chosen": state.get("chosen")}
    files = {**context["chart_files"], **{f"diagram-{mode}.html": d for mode, d in context["diagrams"].items()}}
    return {name: {"html": "".join(render(part, context) for part in parts), "files": files if name == "run" else {}}
            for name, parts in _PARTS.items()}


def cached_page_data(source, state) -> dict:
    """Built again only when the record changed. `source` stands for the record: the live record's text, or the
    finished result itself. `state` is called to get the record when it has to be built."""
    cached = st.session_state.get("_page")
    if cached is None or not (cached[0] is source or isinstance(source, str) and cached[0] == source):
        cached = st.session_state["_page"] = (source, page_data(state()))
    return cached[1]


def mount(name: str, data: dict, on_remove) -> None:
    """One of the two components ("top" or "run"), under a fixed key so that it stays mounted."""
    script = (ASSETS / "app.js").read_text(encoding="utf-8")
    script += _MOUNT.replace("PLOTLY_URL", _plotly_url()).replace("VIEW_ATTRIBUTE", VIEW_ATTRIBUTE)
    component = st.components.v2.component(f"factflow_{name}", html="<main></main>", css=_css(name), js=script)
    component(key=f"ff_{name}", data={**data[name], "turn": st.session_state.get("_turn", 0)},
              on_remove_change=on_remove)
