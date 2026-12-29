"""The app's own part of Inspect, below the shared page: what a saved workflow result holds beyond it."""

import json
from pathlib import Path

import duckdb
import streamlit as st

from src.run import RunState
from src.data import preview
from src.storage import DUCKDB_FILENAME
from src.usage import summarize_usage

from .progress import duration_label, repair_counts
from .model_diagram import model_diagram
from .live import _conceptual
from .story import (analysis_sections, data_test_line, metrics, model_rows, source_files, target_model)
from .presentation import display_table, finding_bullets


def usage_for(state: RunState):
    return state.get("usage") or summarize_usage(state.get("events", []))


def render_usage(state: RunState):
    usage = usage_for(state)
    total = usage["total"]
    st.subheader("Model usage and cost")
    cols = st.columns(5)
    cols[4].metric("Duration", duration_label(state))
    for col, label, key in zip(cols[:3], ("Input tokens", "Output tokens", "Total tokens"),
                               ("input_tokens", "output_tokens", "total_tokens")):
        value = total[key]
        col.metric(label, f"{value:,}" if value is not None else "Unavailable")
    cost = total["estimated_cost_usd"]
    cols[3].metric("Estimated cost · USD", f"${cost:.2f}" if cost is not None else "Unavailable")
    if total.get("cache_read_tokens") is not None:
        st.caption(f"Input includes cache tokens · Uncached: {total['uncached_input_tokens']:,} · "
                   f"Cache read: {total['cache_read_tokens']:,} · Cache write: {total['cache_write_tokens']:,}")
    if usage["agents"]:
        st.dataframe([
            {"Agent": row["agent"], "Model": row["models"], "Calls": row["model_calls"],
             "Input tokens": row["input_tokens"], "Output tokens": row["output_tokens"],
             "Cache read": row.get("cache_read_tokens"), "Cache write": row.get("cache_write_tokens"),
             "Total tokens": row["total_tokens"], "Estimated USD": row["estimated_cost_usd"],
             "Usage": row["usage_status"]} for row in usage["agents"]
        ], hide_index=True, width="stretch", column_config={"Estimated USD": st.column_config.NumberColumn(format="$%.2f")})
    st.caption(f"Usage: {total['usage_status']}. Reported responses include repairs and tool cycles; "
               "unreported usage is unavailable. Costs are list-price estimates, not invoices. "
               f"{usage['pricing_basis']}.")


def _preview(database, schema, name):
    if not database.exists():
        st.info("This run's stored database has expired. Saved model details and dashboard artifacts remain available.")
        return
    try:
        st.dataframe(display_table(preview(database, schema, name)), width="stretch")
    except (OSError, duckdb.Error):
        st.warning("This table is unavailable in the saved database. Its recorded schema and diagnostics are still available.")


def _source_tables(state, database):
    for item in source_files(state):
        with st.expander(f"Source table · {item['name']}"):
            _preview(database, "raw", item["name"])


def _diagram(state):
    target = target_model(state)
    facts = target.get("facts", [])
    if not (facts or target.get("dimensions")):
        return
    with st.expander("Data model diagram"):
        scope_col, fields_col = st.columns([3, 1])
        scope = scope_col.selectbox("Diagram scope", ["All models", *[f["name"] for f in facts]],
                                    key=f"diagram_scope_{state['run_id']}")
        all_fields = fields_col.toggle("Show all fields", value=False, key=f"diagram_details_{state['run_id']}")
        st.iframe(model_diagram(target, state.get("model_schemas", {}),
                                fact_name=None if scope == "All models" else scope,
                                all_fields=all_fields, dark=st.context.theme.type == "dark"), height=490)
        st.dataframe(model_rows(state), hide_index=True, width="stretch")


def _built_tables(state, database):
    names = state.get("model_names", [])
    validation = any(e.get("stage") == "validation and repair" and e.get("kind") == "done"
                     for e in state.get("events", []))
    with st.expander("Built tables"):
        if validation:
            st.success("The built models passed database validation.")
        elif names:
            st.warning("Tables are available, but model validation did not complete.")
        else:
            st.info("No built models are available for this run.")
        # The page shows these two once the tables are built; a run that stopped before that shows them only here.
        if state["status"] == "failed":
            if line := data_test_line(state):
                st.markdown(f"**{line['passed']} of {line['total']} data tests passed**")
            if state.get("dbt_explanation"):
                st.markdown(state["dbt_explanation"])
        if names:
            name = st.selectbox("Model preview", names, key=f"model_{state['run_id']}")
            _preview(database, "main", name)
            fields = state.get("model_schemas", {}).get(name, {})
            if fields:
                st.caption("Model schema")
                st.dataframe([{"Column": column, "Type": dtype} for column, dtype in fields.items()],
                             hide_index=True, width="stretch")


def _observations(state):
    """What records made before the Analyst's results replaced findings still hold."""
    findings = state.get("findings", [])
    if state["status"] != "complete" or not any(f.get("text") or f.get("evidence") for f in findings):
        return
    with st.expander("Analysis observations and evidence"):
        for section in analysis_sections(state):
            st.subheader(section["title"])
            for result in section["results"]:
                index = result["index"]
                finding = findings[index] if index < len(findings) else {}
                if finding.get("text"):
                    st.markdown("**Analysis Observations**")
                    st.table([{"Observation": " ".join(item.split())}
                              for item in finding_bullets(finding["text"])], hide_index=True)
                if finding.get("evidence"):
                    with st.expander("Supporting evidence"):
                        for evidence in finding["evidence"]:
                            st.caption(f"Evidence {evidence['id']}")
                            st.dataframe(display_table([row.get("values", row) for row in evidence["rows"]]),
                                         hide_index=True, width="stretch")
                            if evidence.get("truncated"):
                                st.caption("This evidence preview is truncated; its selection is recorded in Inspect.")


def _unresolved_issues(issues, *, key):
    with st.expander("Unresolved issues", key=key):
        for issue in issues:
            st.write(issue)
        if not issues:
            st.caption("None recorded")


def render_inspect(state: RunState, *, saved=False):
    """What only the app shows about a finished or failed run. The shared page's Inspect section has the trace
    link, the usage numbers and each agent's log."""
    events = state.get("events", [])
    database = Path(state["run_dir"]) / DUCKDB_FILENAME
    if saved:
        st.caption(f"Saved run: {state['run_id']} · Model execution disabled")
    for column, (label, value) in zip(st.columns(6), metrics(state).items()):
        column.metric(label, value or "Unavailable")
    render_usage(state)
    st.caption(f"Run ID: {state['run_id']} · Status: {state['status']} · Duration: {duration_label(state)}")
    if state.get("error"):
        with st.expander("Failure diagnostics"):
            st.code(state["error"], language=None)
    source_issues = [
        f"{r['orphan_rows']} orphan rows: {r['from']} → {r['to']}"
        for r in state.get("relationships", []) if r.get("orphan_rows")
    ] + [
        f"{name}: {profile['duplicate_rows']} duplicate rows"
        for name, profile in state.get("profiles", {}).items() if profile.get("duplicate_rows")
    ]
    analysis_issues = state.get("analysis", {}).get("warnings", [])
    finding_issues = [issue for finding in state.get("findings", []) for issue in finding.get("caveats", [])]
    plan = state.get("plan", {})
    with st.expander("Unresolved issues by stage"):
        st.subheader("Source profiling")
        _unresolved_issues(source_issues, key=f"source_issues_{state['run_id']}")
        st.subheader("Conceptual modelling")
        with st.expander("Unresolved issues", key=f"conceptual_issues_{state['run_id']}"):
            for title, key in (("Assumptions", "assumptions"), ("Unresolved questions", "unresolved_questions")):
                st.markdown(f"**{title}**")
                st.table([{title: " ".join(str(item).split())} for item in plan.get(key, [])]
                         or [{title: "None recorded"}], hide_index=True)
        st.subheader("Analysis")
        _unresolved_issues(analysis_issues, key=f"analysis_issues_{state['run_id']}")
        if finding_issues:
            st.subheader("Finding interpretation (saved run)")
            _unresolved_issues(finding_issues, key=f"finding_issues_{state['run_id']}")
        st.subheader("Plotting")
        _unresolved_issues([
            f"Chart skipped: {attempt['title']}. {attempt.get('error', '')}"
            for attempt in state.get("plot_attempts", []) if attempt.get("status") == "skipped"
        ], key=f"plotting_issues_{state['run_id']}")
        known_issues = set(source_issues + analysis_issues + finding_issues)
        unassigned = [issue for issue in state.get("quality_warnings", []) if issue not in known_issues]
        if unassigned:
            st.subheader("Other run diagnostics")
            st.caption("These recorded issues have no identifiable source stage.")
            _unresolved_issues(unassigned, key=f"other_issues_{state['run_id']}")
    with st.expander("Conceptual model tables"):
        # Full grains and business process/entity names appear on neither tab 3 nor tab 4.
        _conceptual(state, [e for e in events if e.get("stage") == "conceptual modelling"])
    _diagram(state)
    _source_tables(state, database)
    _built_tables(state, database)
    _observations(state)
    with st.expander("Validation and repairs"):
        st.dataframe([{"Stage": stage, "Repairs attempted": count} for stage, count in repair_counts(state).items()],
                     hide_index=True, width="stretch")
    with st.expander("All recorded events"):
        st.dataframe([{"Time": e.get("time"), "Stage": e.get("stage"), "Event": e.get("kind"),
                       "Message": e.get("message")} for e in events],
                     hide_index=True, width="stretch", height=420)
    passed = {item["command"]: item for item in state.get("dbt_runs", []) if item.get("ok")}
    for command in ("compile", "build", "test"):
        item = passed.get(command)
        if not item:
            continue
        with st.expander(f"dbt {command} · passed"):
            st.code(item["output"], language=None)
    # The setup is for evaluation; visitors aren't shown it.
    diagnostics = {key: value for key, value in state.items() if key not in ("setup", "setup_changes")}
    st.download_button("Download run diagnostics · JSON", json.dumps(diagnostics, indent=2, default=str),
                       file_name=f"{state['run_id']}_diagnostics.json", mime="application/json")
