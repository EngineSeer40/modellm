"""Result, model and diagnostic views over a saved workflow result."""

import json
from pathlib import Path

import duckdb
import plotly.io as pio
import streamlit as st

from src.run import RunState
from src.data import preview
from src.storage import DUCKDB_FILENAME
from src.usage import summarize_usage

from .progress import duration_label, failure_message, project_progress, repair_counts
from .model_diagram import model_diagram
from .live import _conceptual
from .story import metrics, story_cards
from .presentation import concise_numbers, display_table, finding_bullets, format_chart


def usage_for(state: RunState):
    return state.get("usage") or summarize_usage(state.get("events", []))


def render_progress(phases):
    symbols = {"pending": "○", "running": "◉", "repairing": "↻", "checking": "◉",
               "complete": "✓", "failed": "✕"}
    for phase in phases:
        status = phase["status"]
        detail = "Correcting a validation issue automatically." if status == "repairing" else phase["detail"]
        if status == "complete":
            detail = "Completed"
        elif status == "pending":
            detail = "Waiting"
        elif status == "failed":
            detail = "Could not complete this stage"
        repair_note = f" · {phase['repairs']} repair(s) attempted" if phase["repairs"] else ""
        st.markdown(f"{symbols[status]} **{phase['label']}**")
        st.caption(detail + repair_note)


def render_outcome(state: RunState):
    if state["status"] == "failed":
        st.error(failure_message(state))
        st.caption(f"Run ID: {state['run_id']} · Diagnostics and usage are in Inspect.")
    elif state["status"] == "complete":
        st.success("Analysis completed. Your dashboard is ready.")
    else:
        st.info("This run has not completed.")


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


def _no_run(message="Run an analysis to see this tab."):
    st.info(message)


def _preview(database, schema, name):
    if not database.exists():
        st.info("This run's stored database has expired. Saved model details and dashboard artifacts remain available.")
        return
    try:
        st.dataframe(display_table(preview(database, schema, name)), width="stretch")
    except (OSError, duckdb.Error):
        st.warning("This table is unavailable in the saved database. Its recorded schema and diagnostics are still available.")


def _card(headline, detail=None, *, badge=None):
    with st.container(border=True):
        st.markdown((f":gray-badge[{badge}] " if badge else "") + headline)
        if detail and " ".join(detail.split()) != " ".join(headline.split()):
            with st.expander("In the agent's words"):
                st.write(detail)


def _target(state):
    plan = state.get("plan", {})
    return plan, plan.get("target_model", plan)


def render_data(state: RunState | None):
    if not state:
        return _no_run("Run an analysis to inspect its source files.")
    profiles = state.get("profiles", {})
    raw_names = state.get("raw_names", [])
    database = Path(state["run_dir"]) / DUCKDB_FILENAME
    st.subheader(f"{len(raw_names)} related file{'s' if len(raw_names) != 1 else ''}, as uploaded")
    for name in raw_names:
        profile = profiles.get(name, {})
        columns = profile.get("columns", [])
        rows = profile.get("rows")
        label = f"**{name}**" + (f" · {rows:,} rows · {len(columns)} columns" if rows is not None else "")
        with st.expander(label):
            _preview(database, "raw", name)
            if columns:
                st.caption("Column profile")
                st.dataframe([{"Column": c["name"], "Type": c["type"], "Nulls": c["nulls"],
                               "Distinct values": c["distinct"], "Unique": c["unique"]}
                              for c in columns], hide_index=True, width="stretch")
    if not raw_names:
        st.info("No source files are recorded for this run.")


def render_noticed(state: RunState | None):
    if not state:
        return _no_run("Run an analysis to see what the agent noticed.")
    cards = story_cards(state)
    for column, (title, key, badge) in zip(st.columns(3), (
            ("Noticed", "noticed", None), ("Assumed", "assumed", None), ("Couldn't settle", "unsettled", "open"))):
        with column:
            st.subheader(title)
            for item in cards[key]:
                _card(item["headline"], item["detail"], badge=badge)
            if not cards[key]:
                st.caption("None recorded")


def render_model(state: RunState | None):
    if not state:
        return _no_run("Run an analysis to inspect its data model.")
    database = Path(state["run_dir"]) / DUCKDB_FILENAME
    _, target = _target(state)
    dimensions, facts = target.get("dimensions", []), target.get("facts", [])
    if dimensions or facts:
        st.subheader("The data model")
        scope_col, fields_col = st.columns([3, 1])
        scope = scope_col.selectbox("Diagram scope", ["All models", *[f["name"] for f in facts]],
                                    key=f"diagram_scope_{state['run_id']}")
        all_fields = fields_col.toggle("Show all fields", value=False, key=f"diagram_details_{state['run_id']}")
        st.caption("Facts in teal · Dimensions in blue · Connections use declared field pairs, not inferred foreign keys.")
        st.iframe(model_diagram(target, state.get("model_schemas", {}),
                                fact_name=None if scope == "All models" else scope,
                                all_fields=all_fields, dark=st.context.theme.type == "dark"), height=490)
        st.dataframe([{"Table": m["name"], "Role": role, "One row is": m["grain"].split(".")[0]}
                      for role, models in (("Fact", facts), ("Dimension", dimensions)) for m in models],
                     hide_index=True, width="stretch")
    else:
        st.info("No accepted model plan is available for this run.")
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
        if names:
            name = st.selectbox("Model preview", names, key=f"model_{state['run_id']}")
            _preview(database, "main", name)
            fields = state.get("model_schemas", {}).get(name, {})
            if fields:
                st.caption("Model schema")
                st.dataframe([{"Column": column, "Type": dtype} for column, dtype in fields.items()],
                             hide_index=True, width="stretch")


def render_why(state: RunState | None):
    if not state:
        return _no_run("Run an analysis to see why its model is built this way.")
    _, target = _target(state)
    facts = target.get("facts", [])
    notes = {n["fact"]: n for n in story_cards(state)["fact_notes"]}
    if not facts:
        st.info("No accepted model plan is available for this run.")
    for start in range(0, len(facts), 2):
        for column, fact in zip(st.columns(2), facts[start:start + 2]):
            with column:
                note = notes.get(fact["name"], {})
                _card(note.get("headline") or f"**{fact['name']}**", note.get("detail"))
                st.dataframe([{"Joins to": link["dimension_model"],
                               "On": ", ".join(pair["fact_field"] for pair in link["key_pairs"])}
                              for link in fact.get("dimension_links", [])], hide_index=True, width="stretch")
    passed, _, total = metrics(state)["Data tests"].partition(" / ")
    if state.get("dbt_results"):
        first_try = not state.get("repair_attempts") and len(state.get("dbt_attempts", [])) <= 1
        st.success(f"Built with dbt: **{passed} of {total} data tests passed**" + (" on the first attempt." if first_try else "."))
    if state.get("dbt_explanation"):
        with st.expander("How it was built"):
            st.markdown(state["dbt_explanation"])


def render_analysis(state: RunState | None):
    if not state:
        return _no_run("Upload related datasets and describe your question in Run to create a dashboard.")
    if state["status"] != "complete":
        render_outcome(state)
        st.info("A completed run is required to display the dashboard. The other tabs show whatever was built so far.")
        return
    run_dir = Path(state["run_dir"])
    analyses = state.get("analysis", {}).get("analyses", [])
    concepts = list(dict.fromkeys(item.get("concept_id", item["title"]) for item in analyses))
    for concept in concepts:
        related = [(index, item) for index, item in enumerate(analyses)
                   if item.get("concept_id", item["title"]) == concept]
        related = [(index, item) for index, item in related
                   if any(chart["result_index"] == index for chart in state.get("charts", []))
                   or "plot_attempts" not in state]
        if not related:
            continue
        st.divider()
        st.subheader(related[0][1]["title"])
        if related[0][1].get("question"):
            st.caption(related[0][1]["question"])
        for index, analysis in related:
            charts = [chart for chart in state.get("charts", []) if chart["result_index"] == index]
            skipped = [attempt for attempt in state.get("plot_attempts", [])
                       if attempt.get("result_index") == index and attempt.get("status") == "skipped"]
            if not charts and not skipped:
                charts = [{"title": analysis["title"], "file": f"chart_{index}.json"}]
            for chart in charts:
                if len(charts) > 1 and chart["title"] != related[0][1]["title"]:
                    st.caption(chart["title"])
                path = run_dir / chart["file"]
                if path.exists():
                    st.plotly_chart(format_chart(pio.read_json(path)), width="stretch", key=f"chart_{state['run_id']}_{chart['file']}")
                else:
                    st.caption("This saved chart is unavailable. The methodology remains below.")
            findings = state.get("findings", [])
            finding = findings[index] if index < len(findings) else {}
            if finding.get("text"):
                st.markdown("**Analysis Observations**")
                st.table([{"Observation": " ".join(item.split())}
                          for item in finding_bullets(finding["text"])], hide_index=True)
            if finding.get("evidence"):
                with st.expander("Supporting evidence"):
                    for evidence in finding["evidence"]:
                        st.caption(f"Evidence {evidence['id']}")
                        st.dataframe(display_table([row.get("values", row) for row in evidence["rows"]]), hide_index=True, width="stretch")
                        if evidence.get("truncated"):
                            st.caption("This evidence preview is truncated; its selection is recorded in Inspect.")
            with st.expander("How this was calculated"):
                methodology = finding.get("methodology") or {
                    "question": analysis.get("question"), "population": analysis.get("population_definition"),
                    "observation rule": analysis.get("observation_rule"), "grain": analysis.get("grain"),
                    "rationale": analysis.get("rationale"),
                }
                for label, value in methodology.items():
                    if value:
                        st.markdown(f"**{label.replace('_', ' ').capitalize()}**")
                        st.write(concise_numbers(value))


def _unresolved_issues(issues, *, key):
    with st.expander("Unresolved issues", key=key):
        for issue in issues:
            st.write(issue)
        if not issues:
            st.caption("None recorded")


def render_inspect(state: RunState | None):
    st.header("Inspect")
    if not state:
        st.info("Run details and diagnostics appear here after execution.")
        return
    events = state.get("events", [])
    if trace_url := state.get("langfuse_trace_url"):
        with st.container(border=True):
            st.markdown("### 🪢 The full agent trace, in Langfuse")
            st.markdown("Every prompt, model reply, tool call and SQL query from all four agents, in order, with timings, "
                        "tokens and cost. [Langfuse](https://langfuse.com) is an open-source observability tool for LLM applications.")
            st.link_button("Open this run's trace", trace_url, type="primary")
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
            f"Chart skipped: {attempt['title']}. {attempt['error']}"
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
        _conceptual(state, [e for e in events if e.get("stage") == "conceptual modelling"], decisions_as_table=True)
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
    st.download_button("Download run diagnostics · JSON", json.dumps(state, indent=2, default=str),
                       file_name=f"{state['run_id']}_diagnostics.json", mime="application/json")
