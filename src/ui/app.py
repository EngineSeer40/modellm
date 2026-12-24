"""Streamlit composition and request handling."""

import json
import logging
import secrets
import threading
from html import escape
from pathlib import Path

import streamlit as st

from samples.sample_questions import (
    SAMPLE_CHURN,
    SAMPLE_CHURN_FILES,
    SAMPLE_SURVEY,
    SAMPLE_SURVEY_FILES,
)
from src.config import ReleaseSettings, boolean
from src.execution import RunManager
from src.run import RunState

from .run_page import VIEW_ATTRIBUTE, cached_page_data, mount, palette, scale
from .saved_run import load_saved_run
from .static_demo import single_file
from .views import render_inspect

logger = logging.getLogger(__name__)

FORM_HEADING = "Add data and describe what you are looking for"
PUBLIC_TRACE_NOTICE = ("Samples of your data will be publicly readable in the run's trace. "
                       "Don't upload anything private.")
UPLOAD_TYPES = ("csv", "parquet", "json", "jsonl", "ndjson")
DEMO_DATASETS = {
    "churn": (SAMPLE_CHURN_FILES, SAMPLE_CHURN),
    "survey": (SAMPLE_SURVEY_FILES, SAMPLE_SURVEY),
}

# The form, drawn as part of the demo's page: its box, type and colours. The colours are the page's variables.
FORM_STYLES = """
.st-key-ff_form { color: var(--text); }
.st-key-ff_box, .st-key-ff_form [data-testid="stExpander"] details {
  border: 1px solid var(--border); border-radius: 0.5rem;
}
.st-key-ff_box { padding: 1rem; }
/* The expander is "Failure diagnostics", after a run that could not start. */
.st-key-ff_form [data-testid="stExpander"] summary { padding: 1rem; background: none; border: 0; }
.st-key-ff_form [data-testid="stExpander"] details[open] > summary { padding-bottom: 0.2rem; }
.st-key-ff_form [data-testid="stExpander"] summary p { font-size: var(--head); font-weight: 700; line-height: var(--line-head); }
.st-key-ff_form [data-testid="stExpander"] summary:hover p { color: var(--accent); }
.st-key-ff_form [data-testid="stExpanderDetails"] { padding: 0 1rem 1rem; }
.st-key-ff_form [data-testid="stExpanderDetails"] > [data-testid="stVerticalBlock"] { gap: 0; }
.st-key-ff_form h2.ff-heading {
  font: 700 var(--head)/var(--line-head) "Source Sans", sans-serif; margin: 0 0 0.2rem; padding: 0; color: var(--text);
}
/* Two columns in one grid row: the three buttons take exactly the height of the question box. */
.st-key-ff_grid { display: grid; grid-template-columns: clamp(6rem, 9%, 7.5rem) minmax(0, 1fr); column-gap: 0.75rem; }
.st-key-ff_grid > div { display: flex; flex-direction: column; min-width: 0; width: 100%; align-self: stretch !important; }
.st-key-ff_data, .st-key-ff_ask { flex: 1; width: 100%; }
.st-key-ff_form .ff-label { font-size: var(--body); font-weight: 600; line-height: var(--line); padding: 0.35rem 0; }
.st-key-ff_data > div:has(> .st-key-ff_sources) { flex: 1; display: flex; flex-direction: column; }
.st-key-ff_sources { flex: 1; display: grid !important; grid-template-rows: repeat(3, minmax(0, 1fr)); gap: 0.5rem; }
.st-key-ff_sources > div, .st-key-ff_sources .stButton, .st-key-ff_sources .stButton > div,
.st-key-ff_sources [data-testid="stFileUploader"], .st-key-ff_sources [data-testid="stFileUploaderDropzone"],
.st-key-ff_sources [data-testid="stFileUploaderDropzone"] > span {
  width: 100% !important; height: 100%; min-height: 0; margin: 0;
}
.st-key-ff_sources > div { position: relative; }
.st-key-ff_sources [data-testid="stFileUploaderDropzone"] { display: block; padding: 0; background: none; border: 0; }
.st-key-ff_sources [data-testid="stFileUploaderDropzone"] > :not(span):not(button),
.st-key-ff_sources [data-testid="stFileUploaderDropzoneInstructions"] { display: none; }
.st-key-ff_sources button {
  --hue: var(--blue); width: 100%; height: 100%; min-height: 0; padding: 0.25rem 0.4rem; position: relative;
  --tint: var(--blue-bg); color: var(--hue); border-radius: 0.5rem;
  background: color-mix(in srgb, var(--tint) 33%, var(--bg));
  border: 1px solid color-mix(in srgb, var(--hue) 50%, transparent);
}
.st-key-ff_sources button p, .st-key-ff_sources [data-testid="stFileUploaderDropzone"] button::after {
  font-size: var(--small); font-weight: 600; line-height: var(--line-tight); text-align: center; white-space: normal;
}
.st-key-ff_sources [data-testid="stFileUploaderDropzone"] button { --hue: var(--green); --tint: var(--green-bg); font-size: 0; }
.st-key-ff_sources [data-testid="stFileUploaderDropzone"] button > * { display: none; }
.st-key-ff_sources [data-testid="stFileUploaderDropzone"] button::after { content: "Upload data"; }
.st-key-ff_sources button:hover:not(:disabled) {
  background: color-mix(in srgb, var(--tint) 65%, var(--bg)); border-color: var(--hue); color: var(--hue);
}
.st-key-ff_sources button:focus-visible { outline: 2px solid var(--link); outline-offset: 2px; box-shadow: none; }
.st-key-ff_sources button:disabled { opacity: 0.5; }
/* The chosen demo: a full-strength ring and a tick in the corner, neither of which moves the label. */
.st-key-ff_sources [class*="_demo_chosen"] button { border-color: var(--hue); box-shadow: 0 0 0 1px var(--hue); }
.st-key-ff_sources [class*="_demo_chosen"] button::after {
  content: "✓"; position: absolute; top: 0.3rem; right: 0.45rem; font: 400 var(--small)/1 "Source Sans", sans-serif;
}
/* The question box. */
.st-key-ff_ask [data-testid="stTextAreaRootElement"] {
  background: var(--bg); border: 1px solid var(--border); border-radius: 0.5rem;
}
.st-key-ff_ask [data-testid="stTextAreaRootElement"]:focus-within { border-color: var(--link); }
.st-key-ff_ask textarea {
  font: var(--body)/var(--line) "Source Sans", sans-serif !important; color: var(--text); padding: 0.6rem 0.75rem !important;
  background: transparent;
}
.st-key-ff_ask textarea::placeholder { color: var(--muted); }
/* Start under the question box, in the type of the demo's primary button; the limits beside it. */
.st-key-ff_start button p { font-size: var(--body); font-weight: 400; line-height: var(--line); }
.st-key-ff_start { margin-top: 0.75rem; padding-left: calc(clamp(6rem, 9%, 7.5rem) + 0.75rem); column-gap: 1rem; row-gap: 0.5rem; }
.st-key-ff_start > div { width: auto !important; flex: 0 0 auto; }
.st-key-ff_start > div:has(.ff-limits) { flex: 1 1 18rem; min-width: 0; }
.st-key-ff_form .ff-limits { margin: 0; font-size: var(--small); line-height: var(--line); color: var(--muted); }
.st-key-ff_form .ff-notice.ff-too-big:empty { display: none; }
.st-key-ff_form .ff-notice { margin-top: 0.75rem; border-radius: 0.5rem; padding: 0.75rem 1rem; background: var(--red-bg);
  font-size: var(--body); line-height: var(--line); }
/* A finished run in an app that stops itself: the time left, and the page as a file. */
.st-key-ff_keep { margin: 0.75rem 0; column-gap: 1rem; row-gap: 0.5rem; }
.st-key-ff_keep > div { width: auto !important; min-width: 0; flex: 0 1 auto; }
.st-key-ff_form .ff-closing { margin: 0; font-size: var(--body); line-height: var(--line); }
.st-key-ff_keep button { background: var(--bg); color: var(--text); border: 1px solid var(--border); border-radius: 0.5rem; }
.st-key-ff_keep button:hover { border-color: var(--accent); color: var(--accent); }
.st-key-ff_keep button p { font-size: var(--body); font-weight: 400; line-height: var(--line); }
@media (max-width: 700px) {
  .st-key-ff_grid { grid-template-columns: minmax(0, 1fr); }
  .st-key-ff_sources { flex: none; grid-template-rows: 3.5rem; grid-template-columns: repeat(3, minmax(0, 1fr)); }
  .st-key-ff_sources [class*="_demo_chosen"] button::after { top: 0.15rem; right: 0.25rem; }
  .st-key-ff_ask { margin-top: 0.5rem; }
  .st-key-ff_start { padding-left: 0; }
}
"""

# Only the browser knows of a file over the upload limit: the uploader refuses it there and sends nothing. This reads
# the refused names off the uploader's file chips, names them in the notice and takes the chips away again, which
# brings back the upload button. The next choice, a demo or Start clears the notice.
REFUSED_UPLOADS_SCRIPT = """
<script>
if (!window.ffRefused) {
  const names = window.ffRefused = {large: new Set(), failed: new Set()};
  const zone = ".st-key-ff_sources [data-testid=stFileUploaderDropzone]";
  const clear = () => { names.large.clear(); names.failed.clear(); show(); };
  const show = () => {
    const notice = document.querySelector(".st-key-ff_form .ff-too-big");
    if (!notice) return;
    const large = [...names.large], failed = [...names.failed];
    const text = [
      large.length && `Not added: ${large.join(", ")}. ${large.length > 1 ? "Each" : "It"} is larger than the LIMIT MB limit.`,
      failed.length && `Not added: ${failed.join(", ")}. The upload failed.`,
    ].filter(Boolean).join(" ");
    if (notice.textContent !== text) notice.textContent = text;
  };
  const chosen = event => { if (event.target.closest?.(zone)) clear(); };
  document.addEventListener("change", chosen, true);
  document.addEventListener("drop", chosen, true);
  document.addEventListener("click", event => {
    if (event.target.closest?.(".st-key-ff_sources button, .st-key-ff_start button") && !event.target.closest(zone)) clear();
  }, true);
  new MutationObserver(() => {
    for (const chip of document.querySelectorAll(`${zone} [data-testid=stFileChip][aria-invalid=true]`)) {
      const name = chip.querySelector("[data-testid=stFileChipName]").title;
      // The uploader's own words for its size check.
      const large = /or smaller/.test(chip.getAttribute("aria-label") + chip.textContent);
      (large ? names.large : names.failed).add(name);
      chip.querySelector("[data-testid=stFileChipDeleteBtn] button").click();
    }
    show();
  }).observe(document.body, {childList: true, subtree: true});
}
</script>
"""


_manager, _manager_lock = None, threading.Lock()


def run_manager() -> RunManager:
    """The process's one run manager, asked for by the page and by the self-stop timer. Not a Streamlit cache: a
    browser's clear_cache message empties those, and a second manager would allow a second run at once."""
    global _manager
    with _manager_lock:
        if _manager is None:
            _manager = RunManager(ReleaseSettings.from_env())
        return _manager


def _forget_run_manager():
    """For tests: the next call builds a new manager."""
    global _manager
    _manager = None


run_manager.clear = _forget_run_manager


def _live_access(settings):
    if not settings.live_enabled:
        st.info("Live runs are currently disabled.")
        return False
    return True


def _collect_run():
    """Poll only this session's known snapshot; supervision never depends on reruns."""
    job = st.session_state.get("_run_job")
    if not job:
        return st.session_state.get("result")
    try:
        text = job["workspace"].result_path.read_text()
        if text != job.get("text"):
            job["current"], job["text"] = json.loads(text), text
    except (OSError, ValueError):
        pass
    if job["future"].done():
        try:
            st.session_state["result"] = job["future"].result()
        except Exception as exc:
            st.session_state["ui_run_error"] = f"{type(exc).__name__}: {exc}"
        finally:
            del st.session_state["_run_job"]
        st.rerun()
    return job["current"]


def _insert_demo_data(demo: str):
    """Replace the draft with one complete demo; never merge demo selections."""
    filenames, request = DEMO_DATASETS[demo]
    samples = Path(__file__).resolve().parents[2] / "samples" / demo
    st.session_state["_files"] = {name: (samples / name).read_bytes() for name in filenames}
    st.session_state["_demo"] = demo
    st.session_state["run_request"] = request.strip()


def _chosen_files() -> dict:
    """The files the next run is sent, by name, in order. The app keeps the list: Python cannot take one file
    out of the native uploader."""
    return st.session_state.setdefault("_files", {})


def _absorb_uploads(uploader_key):
    """Move what the uploader holds into the app's list, then start an empty uploader. A file of the same name
    replaces the earlier one. The first accepted upload over a chosen demo replaces its files and question."""
    added = st.session_state.get(uploader_key) or []
    if added:
        kept = {f.name: f.getvalue() for f in added if f.name.rsplit(".", 1)[-1].lower() in UPLOAD_TYPES}
        st.session_state["_refused"] = [f.name for f in added if f.name not in kept]
        if kept:
            if st.session_state.pop("_demo", None):
                _chosen_files().clear()
                # Emptied, not deleted: the form refills a missing question from the last run's.
                st.session_state["run_request"] = ""
            _chosen_files().update(kept)
        st.session_state["_upload_version"] = st.session_state.get("_upload_version", 0) + 1


def _remove_file(name: str):
    _chosen_files().pop(name, None)
    if not _chosen_files():
        st.session_state.pop("_demo", None)


def _remove_from_card():
    """The × in the "Your data" card. The card is in a fragment; the form outside it has to be drawn again too."""
    _remove_file(st.session_state["ff_run"].remove)
    st.session_state["_removed"] = True


def _render_part(name: str):
    """One of the shared page's components, drawn from the live record, else the latest result, else no run."""
    if st.session_state.pop("_removed", False):
        st.rerun()
    job = st.session_state.get("_run_job")
    if job:
        _collect_run()
        source = job.get("text") or job["current"]
    else:
        source = st.session_state.get("result")
    chosen = None
    if source is None:
        chosen = list(_chosen_files())
        source = "before " + json.dumps(chosen)

    def state():
        if chosen is not None:
            return {"release_settings": run_manager().settings.snapshot(), "chosen": chosen}
        record = job["current"] if job else st.session_state["result"]
        record = {**record, "request": record.get("request") or st.session_state.get("_request") or ""}
        if job and "release_settings" not in record:
            # The live record gains its settings snapshot only at the end; the manager holds the same settings.
            record["release_settings"] = run_manager().settings.snapshot()
        return record

    mount(name, cached_page_data(source, state), on_remove=_remove_from_card)


def render_form():
    """The upload and question form, shown only while there is no run and no result."""
    manager = run_manager()
    if not _live_access(manager.settings):
        return
    with st.container(key="ff_box", gap=None):
        st.html(f'<h2 class="ff-heading">{FORM_HEADING}</h2>')
        _form_body(manager)


def _limits_line(limits) -> str:
    parts = ["CSV, Parquet, JSON, JSONL or NDJSON", "2 to 6 files"]
    if limits.max_source_rows is not None:
        parts.append(f"{limits.max_source_rows:,} rows per file")
    if limits.max_source_columns is not None:
        parts.append(f"{limits.max_source_columns:,} columns per file")
    if limits.max_file_bytes is not None:
        parts.append(f"{limits.max_file_bytes / 1024**2:g} MB per file")
    if limits.max_upload_bytes is not None:
        parts.append(f"{limits.max_upload_bytes / 1024**2:g} MB total")
    return " · ".join(parts) + ". Oversized files are rejected, never sampled."


def _traces_are_public() -> bool:
    return boolean("MODELLM_LANGFUSE_ENABLED", False) and boolean("MODELLM_LANGFUSE_PUBLIC", True)


def _notice(text: str):
    st.html(f'<div class="ff-notice" role="alert">{escape(text)}</div>')


def _form_body(manager):
    # Drafts commit when edited, rather than remaining unsubmitted form values. A run that could not start brings
    # the form back with the question it was sent.
    if "run_request" not in st.session_state:
        st.session_state["run_request"] = st.session_state.get("_request", "")
    with st.container(key="ff_grid", gap=None):
        with st.container(key="ff_data", gap=None):
            st.html('<div class="ff-label">Data</div>')
            with st.container(key="ff_sources", gap=None):
                for demo in DEMO_DATASETS:
                    st.button(
                        f"Add {demo.title()} Demo",
                        # The key carries the mark of the chosen demo to the style sheet.
                        key=f"insert_{demo}_demo" + ("_chosen" if st.session_state.get("_demo") == demo else ""),
                        on_click=_insert_demo_data,
                        args=(demo,),
                        wrap=True,
                        width="stretch",
                    )
                uploader_key = f"run_uploads_{st.session_state.get('_upload_version', 0)}"
                st.file_uploader(
                    "Upload data",
                    accept_multiple_files=True,
                    key=uploader_key,
                    on_change=_absorb_uploads,
                    args=(uploader_key,),
                    label_visibility="collapsed",
                )
        with st.container(key="ff_ask", gap=None):
            st.html('<div class="ff-label">What would you like to understand?</div>')
            request = st.text_area(
                "What would you like to understand?",
                value=None,
                key="run_request",
                height=320,
                placeholder="Describe the question, the comparisons you need and any business rules to apply.",
                label_visibility="collapsed",
            )
    with st.container(key="ff_start", horizontal=True, gap=None, vertical_alignment="center"):
        submitted = st.button("Start Modelling", type="primary")
        lines = [_limits_line(manager.settings)]
        if _traces_are_public():
            lines.append(PUBLIC_TRACE_NOTICE)
        st.html("".join(f'<p class="ff-limits">{escape(line, quote=False)}</p>' for line in lines))
    if submitted:
        uploads = list(_chosen_files().items())
        if not (request or "").strip():
            _notice("Describe the business question you want to answer.")
        elif not 2 <= len(uploads) <= 6:
            _notice("Upload between 2 and 6 related datasets.")
        else:
            try:
                owner = st.session_state.setdefault(
                    "_run_owner", secrets.token_urlsafe(32)
                )
                job = manager.submit(uploads, request, owner)
                st.session_state.pop("ui_run_error", None)
                st.session_state["_run_job"] = job
                st.session_state["_request"] = request
                st.session_state["_turn"] = st.session_state.get("_turn", 0) + 1
            except (ValueError, OSError) as exc:
                _notice(str(exc))
                return
            st.rerun()
    refused = st.session_state.pop("_refused", None)
    if refused:
        _notice(f"Not added: {', '.join(refused)}. Use CSV, Parquet, JSON, JSONL or NDJSON files.")
    # The uploader's own size check: its message is hidden inside the button, so this notice names the file.
    st.html('<div class="ff-notice ff-too-big" role="alert"></div>'
            + REFUSED_UPLOADS_SCRIPT.replace("LIMIT", str(st.get_option("server.maxUploadSize"))),
            unsafe_allow_javascript=True)
    if st.session_state.get("ui_run_error"):
        _notice("The run could not start. Your request and uploads are retained.")
        with st.expander("Failure diagnostics"):
            st.code(st.session_state["ui_run_error"], language=None)


@st.fragment(run_every=10)
def _closing_line(minutes_left, unsaved: set, run_id: str):
    """Refreshed by itself, so the time stays current while the rest of the page is left as it is."""
    minutes = minutes_left()
    then = ("This page could not be saved as a file." if run_id in unsaved
            else "Download this page to keep it.")
    st.html(f'<p class="ff-closing">The live app closes in about {minutes} minute{"" if minutes == 1 else "s"}. '
            f'{then}</p>')


def _keep_page(state: dict, minutes_left):
    """The time left and the finished run as one HTML file, which is made only when the button is pressed."""
    state = {**state, "request": state.get("request") or st.session_state.get("_request") or ""}
    run_id = state.get("run_id", "")
    # Written by the download's own thread, which cannot use the session.
    unsaved = st.session_state.setdefault("_unsaved_pages", set())

    def page_file() -> bytes:
        try:
            return single_file(state).encode("utf-8")
        except Exception:
            logger.exception("Could not make the page file of run %s", run_id)
            unsaved.add(run_id)
            raise

    with st.container(key="ff_keep", horizontal=True, gap=None, vertical_alignment="center"):
        _closing_line(minutes_left, unsaved, run_id)
        # Outside the fragment: its file stays registered while the line refreshes.
        st.download_button("Download this page", page_file, file_name="factflow-run.html", mime="text/html",
                           on_click="ignore")


def render_app(*, saved_run=None):
    st.set_option("client.toolbarMode", "viewer")
    st.set_page_config(page_title="FactFlow", layout="wide")
    if saved_run is not None:
        if st.session_state.get("_saved_run_source") != saved_run:
            try:
                st.session_state["result"] = load_saved_run(saved_run)
            except (OSError, ValueError) as exc:
                st.error(f"Could not open saved run: {exc}")
                return
            st.session_state["_saved_run_source"] = saved_run
    styles = """
        <style>
          /* Streamlit 1.65 widget styles set their own fonts; override the text elements. */
          /* The shared page brings its own spacing: the components reach the window's edges and touch each other. */
          [data-testid="stMainBlockContainer"] {
            padding: 0 !important;
            max-width: none !important;
          }
          [data-testid="stMainBlockContainer"] > [data-testid="stVerticalBlock"] {
            gap: 0;
          }
          /* The app's own elements keep the page's side padding. */
          .st-key-ff_form, .st-key-ff_inspect {
            padding: 0 1rem;
          }
          @media (min-width: 864px) {
            .st-key-ff_form, .st-key-ff_inspect {
              padding: 0 5rem;
            }
          }
          /* The app's part of Inspect is on screen only with the page's Inspect section. */
          [data-testid="stLayoutWrapper"]:has(> .st-key-ff_inspect) {
            display: none;
          }
          .stApp:has([VIEW="panel-5"]) [data-testid="stLayoutWrapper"]:has(> .st-key-ff_inspect) {
            display: flex;
          }
          .st-key-ff_inspect {
            padding-bottom: 1rem;
          }
          /* Streamlit's own elements in the app's part of Inspect, on the page's text scale. Its canvas tables draw
             14 px, which only the theme's base size would change. */
          .st-key-ff_inspect code, .st-key-ff_inspect pre, .st-key-ff_inspect [data-testid="stCaptionContainer"],
          .st-key-ff_inspect [data-testid="stCaptionContainer"] p, .st-key-ff_inspect [data-testid="stMetricLabel"] p,
          .st-key-ff_inspect [data-testid="stTable"] table, .st-key-ff_inspect [data-testid="stTable"] p {
            font-size: var(--small) !important;
          }
          .st-key-ff_inspect [data-baseweb="select"], .st-key-ff_inspect [data-baseweb="select"] input,
          [data-testid="stHeader"] button[data-testid="stBaseButton-header"] {
            font-size: var(--small) !important;
          }
          .st-key-ff_inspect summary p {
            font-size: var(--body) !important;
          }
          .st-key-ff_inspect [data-testid="stMetricValue"] {
            font-size: var(--number);
          }
          .st-key-ff_inspect h2 {
            font-size: var(--head) !important;
          }
          .st-key-ff_inspect h3 {
            font-size: var(--sub) !important;
          }
          /* Streamlit's header lies over the page's own: only its menu takes the pointer. */
          [data-testid="stHeader"] {
            background: transparent;
            pointer-events: none;
          }
          [data-testid="stHeader"] button {
            pointer-events: auto;
          }
          /* On a phone the menu moves into the corner, clear of the page's GitHub link. */
          @media (max-width: 700px) {
            [data-testid="stHeader"] button {
              transform: translate(8px, -15px);
            }
          }
          /* Section headings and the tagline (st.header), sized independently. */
          [data-testid="stHeading"] h2 {
            font-size: var(--head) !important;
          }
          [data-testid="stCaptionContainer"],
          [data-testid="stCaptionContainer"] p {
            color: light-dark(#4b5563, #dedede) !important;
          }

          [data-testid="stTableStyledTable"] td {white-space:normal;}
          [data-testid="stTableStyledTable"] [data-testid="stMarkdownContainer"] {
            display:block;width:100%;max-width:none;white-space:normal;
          }
          [data-testid="stAppDeployButton"],
          [data-testid="stMainMenuItem-rerun"],
          [data-testid="stMainMenuItem-autoRerun"],
          [data-testid="stMainMenuItem-clearCache"],
          [data-testid="stMainMenuItem-recordScreencast"] {display:none;}
        </style>
    """
    if "_run_job" in st.session_state:
        _collect_run()
    busy = "_run_job" in st.session_state
    state = st.session_state.get("result")
    st.html(styles.replace("VIEW", VIEW_ATTRIBUTE) + f"<style>{scale()}{palette('.st-key-ff_form')}{FORM_STYLES}</style>")

    # Every run of the script emits these four in this order, so that each keeps its place and stays mounted.
    every = 0.5 if busy else None
    st.fragment(run_every=every)(_render_part)("top")
    with st.container(key="ff_form"):
        if saved_run is None and not busy:
            if not state:
                render_form()
            # Only an app that stops itself tells the time left.
            elif minutes_left := getattr(run_manager(), "minutes_left", None):
                _keep_page(state, minutes_left)
    st.fragment(run_every=every)(_render_part)("run")
    with st.container(key="ff_inspect"):
        if state and not busy:
            with st.expander("Everything recorded for this run"):
                render_inspect(state, saved=saved_run is not None)
