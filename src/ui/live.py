"""Agent strip and the conceptual-model tables shown in Inspect."""

import streamlit as st

from src.run import RunProgress, RunState

from .story import agent_groups, agent_log, log_text


def _proposals(events, name):
    legacy_names = {"ConceptualPlan": "AnalyticalPlan", "DimensionalPlan": "DbtImplementation",
                    "AnalyticalPlan": "AnalysisPlan"}
    names = {name, legacy_names.get(name)}
    proposals = []
    for event in events:
        message = event.get("detail", {}).get("message", {})
        if not isinstance(message, dict):
            continue
        for block in message.get("content", []):
            tool = block.get("toolUse", {})
            if tool.get("name") in names and isinstance(tool.get("input"), dict):
                proposals.append(tool["input"])
    return proposals

def _conceptual(state, events, *, decisions_as_table=False):
    proposals = _proposals(events, "ConceptualPlan")
    plan = state.get("plan") or (proposals[-1] if proposals else None)
    if not plan:
        st.caption("The agent is establishing fact grains, measures, dimensions and relationships. The proposal will appear when returned.")
        return
    target = plan.get("target_model", plan)
    st.caption("Accepted model" if state.get("plan") else "Latest proposed model · awaiting application validation")
    for title, key in (("Proposed facts", "facts"), ("Proposed dimensions", "dimensions")):
        models = target.get(key, [])
        st.markdown(f"**{title}**")
        if models:
            st.dataframe([{"Model": m["name"], "Grain": m.get("grain"),
                           "Process / entity": m.get("business_process", m.get("business_entity"))}
                          for m in models], hide_index=True, width="stretch")
    reasons = [(m["name"], m.get("modelling_rationale")) for m in target.get("facts", [])]
    if any(reason for _, reason in reasons):
        st.markdown("**Modelling decisions**")
        if decisions_as_table:
            st.table([{"Modelling decision": " ".join(f"{name}: {reason}".split())}
                      for name, reason in reasons if reason], hide_index=True)
        else:
            for name, reason in reasons:
                if reason:
                    st.markdown(f"**{name}**")
                    st.write(reason)
    links = [{"Fact": f["name"], "Dimension": link["dimension_model"],
              "Fields": "; ".join(f"{p['fact_field']} → {p['dimension_field']}" for p in link.get("key_pairs", []))}
             for f in target.get("facts", []) for link in f.get("dimension_links", [])]
    if links:
        st.markdown("**Proposed relationships**")
        st.dataframe(links, hide_index=True, width="stretch")


_STRIP_CSS = """<style>
  @keyframes modellm-progress-spin { to { transform: rotate(360deg); } }
  .modellm-progress-spinner {
    width: 0.9rem; height: 0.9rem; border: 2px solid currentColor; border-right-color: transparent;
    border-radius: 50%; animation: modellm-progress-spin 0.8s linear infinite; flex: none;
  }
  .modellm-progress-status {
    display: inline-flex; align-items: center; gap: 0.5rem; white-space: nowrap; font-size: 0.85rem;
    color: light-dark(#137333, #75d99a);
  }
  /* Compact agent boxes: tighter text and spacing than the page defaults. */
  [class*="st-key-agent_box_"] [data-testid="stCaptionContainer"] p {font-size: 0.85rem !important;}
  /* Agents still waiting during a live run are muted. */
  [class*="st-key-agent_box_pending_"] {opacity: 0.55;}
  .modellm-agent-detail {display: flex; align-items: center; gap: 0.6rem; font-size: 0.85rem; opacity: 0.75;}
</style>"""
_BADGES = {"complete": ("green", " ✓"), "running": ("blue", ""), "pending": ("gray", ""), "failed": ("red", " ✗")}
OPEN_AGENT_KEY = "_open_agent"


def _toggle_agent(name: str) -> None:
    st.session_state[OPEN_AGENT_KEY] = None if st.session_state.get(OPEN_AGENT_KEY) == name else name


def render_agent_strip(state: RunState | RunProgress) -> None:
    """The four agents as boxes with status, model, time and one open 'What it did' log; data from story.py only."""
    st.html(_STRIP_CSS)
    st.markdown("##### A multi-agent pipeline: four specialised AI agents")
    st.caption("Each agent's output is checked against a contract before the next agent starts.")
    groups = agent_groups(state)
    chosen = st.session_state.get(OPEN_AGENT_KEY)
    columns = st.columns([10, 1, 10, 1, 10, 1, 10], vertical_alignment="center")
    for index, group in enumerate(groups):
        if index:
            columns[2 * index - 1].markdown("<div style='text-align:center;font-size:1.6rem'>→</div>",
                                            unsafe_allow_html=True)
        colour, mark = _BADGES[group["status"]]
        name, is_open = group["name"], chosen == group["name"]
        with columns[2 * index].container(border=True, gap="xsmall", key=f"agent_box_{group['status']}_{index}"):
            st.markdown(f":{colour}-badge[Agent {group['number']}{mark}] **{name}**")
            seconds = f"{group['seconds']:.0f} s" if group["status"] != "pending" else ""
            detail = " · ".join(part for part in (group["model"], seconds) if part)
            if group["status"] == "running":
                # Same line as the model and time, so the running box keeps the row's height.
                st.html(f'<div class="modellm-agent-detail"><span>{detail}</span>'
                        '<span class="modellm-progress-status" role="status" aria-live="polite">'
                        '<span class="modellm-progress-spinner" aria-hidden="true"></span>Working</span></div>')
            else:
                st.caption(detail or " ")
            st.markdown(f"<p style='font-size:0.85rem;line-height:1.3;min-height:2.6em'>{group['description']}</p>",
                        unsafe_allow_html=True)
            st.button("Hide log ▴" if is_open else "What it did ▾", key=f"agent_log_{index}",
                      type="primary" if is_open else "secondary", width="stretch",
                      on_click=_toggle_agent, args=(name,))
    group = next((g for g in groups if g["name"] == chosen), None)
    if group:
        with st.container(border=True):
            st.markdown(f"**What the {group['name']} did**")
            lines = agent_log(state.get("events", []), group["stages"])
            st.code(log_text(lines) or "Nothing logged yet.", language=None, wrap_lines=True, height=320)
