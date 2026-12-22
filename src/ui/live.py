"""The conceptual-model tables shown in Inspect."""

import streamlit as st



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

def _conceptual(state, events):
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
        st.table([{"Modelling decision": " ".join(f"{name}: {reason}".split())}
                  for name, reason in reasons if reason], hide_index=True)
    links = [{"Fact": f["name"], "Dimension": link["dimension_model"],
              "Fields": "; ".join(f"{p['fact_field']} → {p['dimension_field']}" for p in link.get("key_pairs", []))}
             for f in target.get("facts", []) for link in f.get("dimension_links", [])]
    if links:
        st.markdown("**Proposed relationships**")
        st.dataframe(links, hide_index=True, width="stretch")

