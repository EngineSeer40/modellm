import pytest

from src.ui.progress import STAGE_PHASE, failure_message
from src.ui.story import (AGENTS, agent_groups, agent_log, analysis_sections, data_test_line, fact_notes, log_text,
                          metrics, model_label, model_rows, story_cards)


def ev(stage, kind, message="", second=0):
    return {"time": f"2026-01-01T10:00:{second:02d}+00:00", "stage": stage, "kind": kind, "message": message}


def test_every_stage_belongs_to_one_agent_and_unknown_stages_are_ignored():
    owners = [stage for agent in AGENTS for stage in agent["stages"]]
    assert len(owners) == len(set(owners))
    assert set(STAGE_PHASE) - set(owners) == {"analytical finding"}
    state = {"events": [ev("analytical finding", "start"), ev("mystery", "start")], "status": "running"}
    assert {g["status"] for g in agent_groups(state)} == {"pending"}


def test_agent_durations_models_and_status():
    state = {
        "status": "running",
        "release_settings": {"model_id": "au.anthropic.claude-sonnet-4-6",
                             "plotting_model_id": "au.anthropic.claude-haiku-4-5-20251001-v1:0"},
        "events": [ev("loading data", "start", second=0), ev("conceptual modelling", "done", second=20),
                   ev("generating dbt models", "start", second=21), ev("dbt compile/build/test", "start", second=51)],
    }
    groups = agent_groups(state)
    assert [g["status"] for g in groups] == ["complete", "running", "pending", "pending"]
    assert groups[0]["seconds"] == 20 and groups[1]["seconds"] == 30
    assert [g["model"] for g in groups] == ["Sonnet 4.6", "Sonnet 4.6", "Sonnet 4.6", "Haiku 4.5"]
    assert agent_groups({**state, "status": "failed"})[1]["status"] == "failed"
    assert model_label("custom-model") == "custom-model"


def test_log_filters_bookkeeping_collapses_queries_and_keeps_first_narration_line():
    stages = AGENTS[2]["stages"]
    events = [
        ev("analytical interpretation", "start", "Begin", 1),
        ev("analytical interpretation", "cache_usage", "x", 2),
        ev("analytical interpretation", "model_call", "Calling model", 3),
        ev("analytical interpretation", "model_text", "First line\nsecond", 4),
        ev("analytical interpretation", "model_message", "bookkeeping", 5),
        ev("analytical interpretation", "model_text", " more fragment", 6),
        ev("analytical interpretation", "tool_call", "query_data", 7),
        ev("analytical interpretation", "tool_call", "query_data", 8),
        ev("analytical interpretation", "tool_call", "query_data", 9),
        ev("analytical interpretation", "model_call", "au.anthropic.claude-sonnet-4-6 completed in 3s", 10),
        ev("analysis acceptance", "failure", "bad", 11),
        ev("visualisation generation", "start", "other agent", 12),
    ]
    lines = agent_log(events, stages)
    assert [l.text for l in lines] == ["Begin", "💬 First line", "ran a query against the model",
                                       "Sonnet 4.6 completed in 3s", "bad"]
    assert lines[1].text == "💬 First line"
    assert lines[2].count == 3 and "×3" in log_text(lines)
    assert lines[4].mark == "✗"


def test_python_stages_are_labelled():
    lines = agent_log([ev("loading data", "start", "Reading files")], AGENTS[0]["stages"])
    assert lines[0].text == "(Python) Reading files"


def test_metrics_from_terminal_record_and_missing_usage():
    state = {
        "raw_names": ["a", "b"], "model_names": ["x"], "charts": [{}, {}, {}],
        "dbt_results": [{"name": "test.m.a", "status": "pass"}, {"name": "test.m.b", "status": "fail"},
                        {"name": "model.m.c", "status": "success"}],
        "usage": {"total": {"estimated_cost_usd": 1.297}},
        "events": [ev("loading data", "start", second=0), ev("dashboard completion", "done", second=42)],
    }
    assert metrics(state) == {"Source files": "2", "Model tables": "1", "Data tests": "1 / 2", "Charts": "3",
                              "Run time": "42s", "Model cost": "$1.30"}
    assert metrics({k: v for k, v in state.items() if k != "usage"})["Model cost"] is None


def test_cards_from_contract_5_summary():
    state = {
        "request": "ignored",
        "plan": {"facts": [{"name": "fact_a", "modelling_rationale": "Long reason."}],
                 "summary": {"question": "Who churns?",
                             "observations": [{"headline": "Two sales files", "detail": "Detail"}],
                             "assumptions": [{"headline": "Ids unique", "detail": "Why"}],
                             "open_questions": [{"headline": "Are ids complete?", "detail": "Unclear"}],
                             "fact_notes": [{"fact": "fact_a", "headline": "One row per line"}]}},
    }
    cards = story_cards(state)
    assert cards["question"] == "Who churns?"
    assert cards["noticed"] == [{"headline": "Two sales files", "detail": "Detail"}]
    assert cards["assumed"][0]["headline"] == "Ids unique" and cards["unsettled"][0]["detail"] == "Unclear"
    assert cards["fact_notes"] == [{"fact": "fact_a", "headline": "One row per line", "detail": "Long reason."}]


def test_fallback_cards_from_contract_4_plan():
    state = {
        "request": "\n  Which stores perform best?\nMore text",
        "plan": {"assumptions": ["Ids are unique. Because reasons."], "unresolved_questions": ["Are ids complete?"],
                 "facts": [{"name": "fact_a", "modelling_rationale": "Line grain. It is atomic."}]},
        "events": [ev("conceptual modelling", "model_text", "I looked at"), ev("conceptual modelling", "model_text", " the files. Next."),
                   ev("conceptual modelling", "tool_call", "ConceptualPlan"), ev("conceptual modelling", "model_text", "Done.")],
    }
    cards = story_cards(state)
    assert cards["question"] == "Which stores perform best?"
    assert cards["assumed"] == [{"headline": "Ids are unique.", "detail": "Ids are unique. Because reasons."}]
    assert cards["unsettled"][0]["headline"] == "Are ids complete?"
    assert cards["fact_notes"] == [{"fact": "fact_a", "headline": "Line grain.", "detail": "Line grain. It is atomic."}]
    assert cards["noticed"][0]["detail"] == "I looked at the files. Next. Done."
    assert cards["noticed"][0]["headline"] == "I looked at the files."


def test_lists_show_first_five_items_but_fact_notes_are_not_cut():
    def cards(n):
        return [{"headline": f"h{i}", "detail": f"d{i}"} for i in range(n)]
    facts = [{"name": f"fact_{i}", "modelling_rationale": f"Why {i}."} for i in range(7)]
    with_summary = {"plan": {"facts": facts, "summary": {
        "question": "Q", "observations": cards(7), "assumptions": cards(7), "open_questions": cards(7),
        "fact_notes": [{"fact": f["name"], "headline": "x"} for f in facts]}}}
    shown = story_cards(with_summary)
    for key in ("noticed", "assumed", "unsettled"):
        assert [c["headline"] for c in shown[key]] == [f"h{i}" for i in range(5)]
    assert len(shown["fact_notes"]) == 7

    fallback = {"request": "Q", "plan": {"facts": facts,
                                         "assumptions": [f"A{i}." for i in range(7)],
                                         "unresolved_questions": [f"U{i}?" for i in range(7)]}}
    shown = story_cards(fallback)
    assert [c["headline"] for c in shown["assumed"]] == [f"A{i}." for i in range(5)]
    assert [c["headline"] for c in shown["unsettled"]] == [f"U{i}?" for i in range(5)]
    assert len(shown["fact_notes"]) == 7


def _plan_state():
    plan = {"facts": [{"name": "fct_sales", "grain": "One sale. Per day.", "modelling_rationale": "Sales matter.",
                       "dimension_links": [{"dimension_model": "dim_shop",
                                            "key_pairs": [{"fact_field": "shop_id"}, {"fact_field": "region"}]}]},
                      {"name": "fct_other", "grain": "One other"}],
            "dimensions": [{"name": "dim_shop", "grain": "One shop"}]}
    return {"plan": plan}


def test_model_rows_and_fact_notes_with_joins():
    state = _plan_state()
    assert model_rows(state) == [{"Table": "fct_sales", "Role": "Fact", "One row is": "One sale"},
                                 {"Table": "fct_other", "Role": "Fact", "One row is": "One other"},
                                 {"Table": "dim_shop", "Role": "Dimension", "One row is": "One shop"}]
    first, second = fact_notes(state)
    assert first["headline"] == "Sales matter." and not first["fallback"]
    assert first["joins"] == [{"Joins to": "dim_shop", "On": "shop_id, region"}]
    assert (second["headline"], second["fallback"], second["joins"]) == ("fct_other", True, [])


def test_data_test_line_with_and_without_repairs():
    results = [{"name": "test.a", "status": "pass"}, {"name": "test.b", "status": "fail"}, {"name": "model.c"}]
    assert data_test_line({}) is None
    assert data_test_line({"dbt_results": results, "dbt_attempts": [1]}) == {"passed": "1", "total": "2", "first_attempt": True}
    assert not data_test_line({"dbt_results": results, "repair_attempts": [1]})["first_attempt"]
    assert not data_test_line({"dbt_results": results, "dbt_attempts": [1, 2]})["first_attempt"]


def test_analysis_sections_group_charts_and_skips():
    analyses = [{"title": "Revenue", "concept_id": "c1", "question": "How much?", "grain": "day"},
                {"title": "Revenue by shop", "concept_id": "c1"},
                {"title": "No chart", "concept_id": "c2"}]
    state = {"analysis": {"analyses": analyses}, "findings": [{"methodology": {"grain": "week", "empty": ""}}],
             "charts": [{"result_index": 0, "title": "Revenue", "file": "a.json"},
                        {"result_index": 0, "title": "Revenue split", "file": "b.json"}],
             "plot_attempts": [{"result_index": 0, "status": "skipped", "title": "x", "error": "e"}]}
    [section] = analysis_sections(state)
    assert (section["title"], section["question"]) == ("Revenue", "How much?")
    [first] = section["results"]
    assert [(c["file"], c["show_title"]) for c in first["charts"]] == [("a.json", False), ("b.json", True)]
    assert first["calculation"] == {"grain": "week"}
    assert len(first["skipped"]) == 1
    assert analysis_sections({**state, "charts": [], "plot_attempts": []}) == []  # nothing drawn or skipped: omitted
    old = analysis_sections({"analysis": {"analyses": analyses[:1]}})
    assert old[0]["results"][0]["charts"][0]["file"] == "chart_0.json"


@pytest.mark.parametrize("stage, stopped", [("profiling data", "Modeller"), ("dbt compile/build/test", "dbt engineer"),
                                            ("analysis acceptance", "Analyst"),
                                            ("visualisation generation", "Plotter")])
def test_a_failed_run_blames_the_agent_that_was_at_work(stage, stopped):
    order = ["profiling data", "dbt compile/build/test", "analysis acceptance", "visualisation generation"]
    reached = [ev(s, "start", second=n) for n, s in enumerate(order[:order.index(stage) + 1])]
    state = {"status": "failed", "events": [*reached, ev("dashboard completion", "failure", "boom", 30),
                                            ev("experiment tracking", "failure", "x", 31)]}
    groups = agent_groups(state)
    at = order.index(stage)
    assert [g["state"] for g in groups] == ["done"] * at + ["failed"] + ["waiting"] * (3 - at)
    assert groups[at]["name"] == stopped
    assert failure_message(state) == failure_message({"events": reached})


def test_each_agent_has_its_own_failure_message_and_none_is_blamed_without_events():
    stages = [agent["stages"][0] for agent in AGENTS]
    messages = {failure_message({"status": "failed", "events": [ev(s, "start"), ev("dashboard completion", "failure")]})
                for s in stages}
    unstarted = {"status": "failed", "events": [ev("dashboard completion", "failure")]}
    assert len(messages) == 4 and failure_message(unstarted) not in messages
    assert {g["state"] for g in agent_groups(unstarted)} == {"waiting"}


def test_a_result_whose_charts_were_all_skipped_keeps_its_section():
    state = {"status": "complete", "analysis": {"analyses": [{"title": "Sales", "concept_id": "c"}]}, "charts": [],
             "plot_attempts": [{"result_index": 0, "status": "skipped", "title": "Sales", "error": "e"}]}
    [section] = analysis_sections(state)
    assert section["results"][0]["charts"] == [] and len(section["results"][0]["skipped"]) == 1


def test_a_join_recorded_before_key_pairs_is_shown_by_its_fact_field():
    link = {"dimension_model": "dim_date", "fact_output_field": "date_key", "dimension_key_field": "date_key"}
    state = {"plan": {"target_model": {"facts": [{"name": "fct_sales", "dimension_links": [link]}]}}}
    assert fact_notes(state)[0]["joins"] == [{"Joins to": "dim_date", "On": "date_key"}]
