import json

import pytest

from src.ui.static_demo import build_context, export, markdown, render, single_file

OWNER = "owner-session-7f3a"
SCRIPT = "<script>alert(1)</script>"


def record(status="complete"):
    events = [{"time": f"2026-11-10T02:05:{s:02d}+00:00", "stage": stage, "kind": "done", "message": f"{stage} finished"}
              for s, stage in enumerate(("loading data", "conceptual modelling", "generating dbt models",
                                         "analytical interpretation", "visualisation generation"), 10)]
    events.append({"time": "2026-11-10T02:06:00+00:00", "stage": "generating dbt models", "kind": "done",
                   "message": "Saved to /home/someone/runs/abc/dbt"})
    return {
        "status": status, "run_id": "run-1", "request": f"How many orders?\n{SCRIPT}", "owner": OWNER,
        "started_at_utc": "2026-11-10T02:05:18+00:00", "run_dir": "/home/someone/runs/abc",
        "release_settings": {"model_id": "au.anthropic.claude-sonnet-4-6", "owner": OWNER},
        "langfuse_trace_url": "https://example.test/trace/1", "events": events, "raw_names": ["orders.csv"],
        "profiles": {"orders.csv": {"rows": 1200, "columns": [{"name": "id", "type": "BIGINT", "nulls": 0,
                                                              "distinct": 1200, "unique": True}]}},
        "model_names": ["fact_orders"], "dbt_results": [{"name": "test.a", "status": "pass"}],
        "plan": {"summary": {"question": f"Which stores sell most? {SCRIPT}",
                             "observations": [{"headline": "Orders are **line level**", "detail": "Longer `text`."}],
                             "assumptions": [{"headline": "Net revenue includes returns", "detail": "Because."}],
                             "open_questions": [], "fact_notes": []},
                 "target_model": {"facts": [], "dimensions": []}},
        "usage": {"agents": [], "total": {"input_tokens": 10, "output_tokens": 5, "total_tokens": 15,
                                          "estimated_cost_usd": 1.5, "usage_status": "reported"},
                  "pricing_basis": "List prices"},
    }


def export_record(tmp_path, **changes):
    run = tmp_path / "run"
    run.mkdir()
    (run / "result.json").write_text(json.dumps({**record(), **changes}))
    return export(run, tmp_path / "out").parent


def test_page_holds_question_agents_and_cards(tmp_path):
    html = (export_record(tmp_path) / "index.html").read_text()
    assert "Which stores sell most?" in html
    for name in ("Modeller", "dbt engineer", "Analyst", "Plotter"):
        assert name in html
    assert "Orders are <strong>line level</strong>" in html and "<code>text</code>" in html
    assert "Saved run from 10 November 2026" in html and "Open this run's trace" in html
    assert "<title>" in html and 'property="og:title"' in html


def test_record_text_is_escaped(tmp_path):
    html = (export_record(tmp_path) / "index.html").read_text()
    assert SCRIPT not in html and "&lt;script&gt;alert(1)&lt;/script&gt;" in html
    assert html.count("<script") == 2  # the page's own script tags: app.js and start.js
    assert "<script" not in str(markdown("**<script>x</script>**"))


def test_no_private_strings_in_output(tmp_path):
    out = export_record(tmp_path)
    for name in ("index.html", "style.css", "app.js", "start.js"):
        text = (out / name).read_text()
        assert "/home/" not in text and "run_dir" not in text and OWNER not in text and "someone" not in text


def test_the_exported_demo_has_the_button_to_the_live_app_and_the_downloaded_page_does_not(tmp_path):
    out = export_record(tmp_path)
    html = (out / "index.html").read_text()
    assert "Start the live app" in html.split("</header>")[0] and (out / "start.js").is_file()
    assert 'id="start" hidden' in html  # without scripts there is no button to press
    run = tmp_path / "run"
    page = single_file({**record(), "run_dir": str(run)})
    for absent in ("Start the live app", "start.js", 'id="start"', "/api/start"):
        assert absent not in page


def test_incomplete_run_is_refused_and_nothing_written(tmp_path):
    run = tmp_path / "run"
    run.mkdir()
    (run / "result.json").write_text(json.dumps(record("failed")))
    with pytest.raises(ValueError, match="complete"):
        export(run, tmp_path / "out")
    assert not (tmp_path / "out").exists()


def run_folder(tmp_path, **changes):
    run = tmp_path / "run"
    run.mkdir(exist_ok=True)
    (run / "result.json").write_text(json.dumps({**record(), **changes}))
    return run


def test_previews_stop_at_20_rows(tmp_path):
    import duckdb
    run = run_folder(tmp_path, raw_names=["orders"], profiles={"orders": {"rows": 50, "columns": [
        {"name": "id", "type": "BIGINT", "nulls": 0, "distinct": 50, "unique": True}]}})
    with duckdb.connect(str(run / "modellm.duckdb")) as con:
        con.execute("CREATE SCHEMA raw")
        con.execute("CREATE TABLE raw.orders AS SELECT range AS id, CASE WHEN range = 0 THEN NULL ELSE range / 3 END AS share "
                    "FROM range(50)")
    out = export(run, tmp_path / "out").parent
    html = (out / "index.html").read_text()
    table = html.split("<tbody>")[1].split("</tbody>")[0]
    assert table.count("<tr>") == 20 and "First 20 of 50 rows" in html
    assert "<td>—</td>" in table and "<td>0.33</td>" in table


def test_missing_database_shows_profile_and_a_plain_message(tmp_path):
    run = run_folder(tmp_path)  # no DuckDB file
    html = export(run, tmp_path / "out").read_text()
    assert "stored database is not part of this saved demo" in html and "Column profile" in html


def test_every_chart_has_a_section_and_its_own_file_and_outside_paths_are_not_read(tmp_path):
    import plotly.graph_objects as go
    run = run_folder(tmp_path, analysis={"analyses": [{"title": "Sales", "concept_id": "sales"}]},
                     plot_attempts=[{"title": "Extra", "status": "skipped", "result_index": 0, "error": "/home/x/y"}],
                     charts=[{"result_index": 0, "title": "A", "file": "chart_0_0.json"},
                             {"result_index": 0, "title": "B", "file": "../secret.json"},
                             {"result_index": 0, "title": "C", "file": "missing.json"}])
    (run / "chart_0_0.json").write_text(go.Figure(go.Bar(x=["a"], y=[1])).to_json())
    (tmp_path / "secret.json").write_text('{"data": [], "layout": {"title": {"text": "TOPSECRET"}}}')
    out = export(run, tmp_path / "out").parent
    html = (out / "index.html").read_text()
    assert html.count('class="chart"') == 1 and 'data-src="chart-0-0.json"' in html
    assert html.count("This chart is unavailable.") == 2 and "Chart skipped: Extra." in html
    assert "How this was calculated" in html
    assert sorted(p.name for p in out.glob("chart-*")) == ["chart-0-0.json"]
    assert all("TOPSECRET" not in p.read_text() for p in out.glob("*.json"))
    assert (out / "plotly.min.js").stat().st_size > 1_000_000


def test_data_paths_in_record_text_do_not_reach_output(tmp_path):
    changes = record()
    changes["plan"]["summary"]["observations"] = [{"headline": "Loaded", "detail": "Read /data/runs/abc/orders.csv today"}]
    changes["dbt_explanation"] = "Built in /data/runs/abc/dbt and /tmp/x"
    run = run_folder(tmp_path, **changes)
    out = export(run, tmp_path / "out").parent
    for name in ("index.html", "app.js", "style.css", "diagram-dark.html"):
        path = out / name
        assert not path.exists() or "/data/runs" not in path.read_text()
    assert "[path]" in (out / "index.html").read_text()


def test_a_second_export_removes_the_first_demos_files_and_keeps_others(tmp_path):
    out = tmp_path / "out"
    out.mkdir()
    for name in ("chart-9-9.json", "diagram-old.html", "CNAME"):
        (out / name).write_text("x")
    export(run_folder(tmp_path), out)
    assert not (out / "chart-9-9.json").exists() and not (out / "diagram-old.html").exists()
    assert (out / "CNAME").exists() and (out / "index.html").exists()


def test_a_run_without_cards_warns_but_exports(tmp_path, capsys):
    from src.ui.static_demo import main
    plan = record()["plan"]
    del plan["summary"]
    run = run_folder(tmp_path, plan=plan)
    assert main([str(run), str(tmp_path / "out")]) == 0
    assert "raw agent text" in capsys.readouterr().err and (tmp_path / "out" / "index.html").exists()


def test_the_command_lists_the_files_whose_rows_are_shown(tmp_path, capsys):
    import duckdb
    from src.ui.static_demo import main
    run = run_folder(tmp_path, raw_names=["orders"])
    with duckdb.connect(str(run / "modellm.duckdb")) as con:
        con.execute("CREATE SCHEMA raw")
        con.execute("CREATE TABLE raw.orders AS SELECT 1 AS id")
    assert main([str(run), str(tmp_path / "out")]) == 0
    assert "check that they may be public: orders" in capsys.readouterr().out


def test_local_paths_in_a_chart_file_are_removed(tmp_path):
    import plotly.graph_objects as go
    run = run_folder(tmp_path, analysis={"analyses": [{"title": "Sales", "concept_id": "sales"}]},
                     charts=[{"result_index": 0, "title": "A", "file": "chart_0_0.json"}])
    (run / "chart_0_0.json").write_text(go.Figure(go.Bar(x=["/home/me/secret/a.csv"], y=[1])).to_json())
    out = export(run, tmp_path / "out").parent
    text = (out / "chart-0-0.json").read_text()
    assert "/home/" not in text and "[path]" in text


def test_every_file_the_page_refers_to_is_in_the_output_folder(tmp_path):
    import re
    out = export_record(tmp_path)
    html = (out / "index.html").read_text()
    refs = set(re.findall(r'(?:href|src)="([^"#:]+)"', html)) | set(re.findall(r'data-(?:dark|light)="([^"]+)"', html))
    refs |= set(re.findall(r'url\("([^"]+)"\)', (out / "style.css").read_text()))
    assert {"style.css", "app.js", "start.js", "source-sans.woff2"} <= refs
    assert all((out / ref).is_file() for ref in refs)
    assert (out / "source-sans-OFL.txt").is_file() and (out / "preview.png").is_file()
    assert 'content="https://factflow.blaym.io/preview.png"' in html and "map.style" not in (out / "app.js").read_text()


def result_run(tmp_path, **changes):
    import duckdb
    run = run_folder(tmp_path, analysis={"analyses": [{"title": "Sales", "concept_id": "sales", "question": "How are sales?"}]},
                     charts=[{"result_index": 0, "title": "A", "file": "chart_0_0.json"}],
                     analysis_results=[{"title": "Sales", "result_id": "result_00", "rows": 12000,
                                        "executed_sql": "SELECT * FROM x -- /home/someone/secret.sql"}], **changes)
    with duckdb.connect(str(run / "modellm.duckdb")) as con:
        con.execute("CREATE SCHEMA analysis")
        con.execute("CREATE TABLE analysis.result_00 AS SELECT 'S' || range AS store_code, 40.5 + range AS latitude, "
                    "'/home/someone/' || range AS store_name, range * 1000 AS customer_id, range * 12345 AS revenue, "
                    "range = 0 AS flag FROM range(8)")
    return run


def test_result_rows_and_sql_are_on_the_page_with_paths_removed(tmp_path):
    html = export(result_run(tmp_path), tmp_path / "out").read_text()
    panel = html.split('id="panel-3"')[1].split("</section>")[0]
    assert panel.count("<tr>") == 6 and "First 5 of 12,000 rows" in panel  # header and five rows
    assert "S4" in panel and "S5" not in panel and "49,380" in panel and "<td>4000</td>" in panel
    assert "[path]" in panel and "/home/someone" not in html and "SELECT * FROM x" in panel


def test_the_analyst_card_takes_the_first_text_and_number_that_are_not_keys_or_coordinates(tmp_path):
    html = export(result_run(tmp_path), tmp_path / "out").read_text()
    card = html.split('id="tab-3"')[1].split("</button>")[0]
    assert "<th>store name</th><th><span>revenue</span></th>" in card
    assert "<td>[path]</td><td>0</td>" in card and "<td>49,380</td>" not in card and "<td>12,345</td>" in card
    assert "… 11,997 more" in card and "store_code" not in card and "latitude" not in card


def test_the_page_arrives_on_plotter_with_its_chart_slots_in_the_html(tmp_path):
    import plotly.graph_objects as go
    run = run_folder(tmp_path, analysis={"analyses": [{"title": "Sales", "concept_id": "sales"}]},
                     charts=[{"result_index": 0, "title": "A", "file": "chart_0_0.json"}])
    (run / "chart_0_0.json").write_text(go.Figure(go.Bar(x=["a"], y=[1])).to_json())
    out = export(run, tmp_path / "out").parent
    html = (out / "index.html").read_text()
    assert 'id="tab-4" aria-controls="panel-4" aria-selected="true" tabindex="0"' in html
    assert html.count('aria-selected="true"') == 1 and html.count('role="tab"') == 6
    assert html.count('role="tabpanel"') == 6 and html.count(" hidden>") == 7  # five panels, the error notice and the start button
    assert 'id="panel-4" aria-labelledby="tab-4" class="panel">' in html and 'data-src="chart-0-0.json"' in html
    assert "scrollIntoView" not in (out / "app.js").read_text() and "Try it live" not in html


def test_a_run_without_database_or_charts_still_exports(tmp_path):
    html = export(run_folder(tmp_path), tmp_path / "out").read_text()
    assert "No analysis sections are recorded" in html and "Draws 0 charts" in html and "Answers 0 questions" in html
    assert "<b>0</b> results" in html


def test_short_text_has_no_show_more_button_and_long_text_has_one(tmp_path):
    short = export(run_folder(tmp_path), tmp_path / "out").read_text()
    assert 'class="more-btn"' not in short.split('id="panel-0"')[0]
    long = export(run_folder(tmp_path, request="a\n\nb\nc\nd\ne"), tmp_path / "out2").read_text()
    head = long.split('id="panel-0"')[0]
    assert head.count('class="more-btn" aria-expanded="false"') == 1 and "<pre class=\"plain clip short\">a\nb\nc\nd\ne" in head


def test_the_card_drops_decimals_from_1000_up_but_the_tables_keep_two():
    import pandas as pd
    from src.ui.static_demo import _analyst_preview, _result_table
    frame = pd.DataFrame({"store_name": ["Parramatta Central", "B", "C"], "revenue": [12345.678, 999.5, 1000.0]})
    assert [r[1] for r in _analyst_preview(frame, 3)["rows"]] == ["12,346", "999.50", "1,000"]
    assert [r[1] for r in _result_table(frame, 3)["rows"]] == ["12,345.68", "999.50", "1,000.00"]


def test_hostile_text_in_result_rows_columns_sql_and_model_names_is_escaped(tmp_path):
    import duckdb
    run = run_folder(tmp_path, analysis={"analyses": [{"title": "Sales", "concept_id": "sales"}]},
                     analysis_results=[{"title": "Sales", "result_id": "result_00", "rows": 2,
                                        "executed_sql": f"SELECT 1 -- {SCRIPT}"}],
                     plan={"summary": record()["plan"]["summary"],
                           "target_model": {"facts": [{"name": f"fact_{SCRIPT}", "grain": SCRIPT}], "dimensions": [{"name": f"dim_{SCRIPT}", "grain": SCRIPT}]}})
    with duckdb.connect(str(run / "modellm.duckdb")) as con:
        con.execute("CREATE SCHEMA analysis")
        con.execute(f"""CREATE TABLE analysis.result_00 AS SELECT '{SCRIPT}' AS "<b>name</b>{SCRIPT}", 5.5 AS total""")
    html = export(run, tmp_path / "out").read_text()
    assert SCRIPT not in html and html.count("<script") == 2 and "<b>name</b>" not in html
    assert html.count("&lt;script&gt;") >= 4


def test_the_analyst_card_skips_results_whose_rows_are_all_alike_and_falls_back_to_the_first(tmp_path):
    import duckdb
    def build(second, name):
        (tmp_path / name).mkdir()
        run = run_folder(tmp_path / name, analysis={"analyses": [
            {"title": "A", "concept_id": "a", "question": "q"}, {"title": "B", "concept_id": "b", "question": "q"}]},
            analysis_results=[{"title": "A", "result_id": "result_00", "rows": 3}, {"title": "B", "result_id": "result_01", "rows": 3}])
        with duckdb.connect(str(run / "modellm.duckdb")) as con:
            con.execute("CREATE SCHEMA analysis")
            con.execute("CREATE TABLE analysis.result_00 AS SELECT 'same' AS name, 1 AS amount FROM range(3)")
            con.execute(f"CREATE TABLE analysis.result_01 AS SELECT {second} FROM range(3)")
        card = export(run, tmp_path / (name + "-out")).read_text().split('id="tab-3"')[1].split("</button>")[0]
        return card
    varied = build("'item' || range AS name, range * 5 AS amount", "a")
    assert "<td>item2</td>" in varied and "<td>same</td>" not in varied
    alike = build("'other' AS name, 2 AS amount", "b")
    assert "<td>same</td>" in alike and "<td>other</td>" not in alike


def test_a_chart_saved_without_a_height_is_drawn_at_450_px_and_saved_heights_stay(tmp_path):
    js = (export_record(tmp_path) / "app.js").read_text()
    assert "if (!layout.height) layout.height = 450;" in js


def test_the_analyst_card_number_is_a_declared_measure_and_falls_back_to_names():
    import pandas as pd
    from src.ui.static_demo import _analyst_preview
    frame = pd.DataFrame({"easting_m": [5e5, 5.1e5, 5.2e5], "sample_id": ["a", "b", "c"], "zone": ["N", "S", "E"],
                          "concentration_ppm": [1.5, 2.5, 3.5]})
    spec = {"measures": [{"field": "missing"}, {"field": "concentration_ppm"}], "dimensions": [{"field": "sample_id"}, {"field": "zone"}]}
    assert _analyst_preview(frame, 3, spec)["headers"] == ("zone", "concentration ppm")
    assert _analyst_preview(frame, 3, {"measures": [{"field": "nothing"}]})["headers"] == ("zone", "easting m")  # name-based rule
    assert _analyst_preview(frame, 3, {"measures": "bad", "dimensions": [None]})["headers"] == ("zone", "easting m")


# The keys and events of a run in the order workflow.py writes them; a cut after step n is the record at that moment.
STEPS = (
    ("loading data", "start", {}),
    ("loading data", "done", {"raw_names": ["orders"]}),
    ("profiling data", "done", {"profiles": {"orders": {"rows": 3, "columns": []}}}),
    ("conceptual modelling", "model_text", {"conceptual_attempts": [{"proposal": {}}]}),
    ("conceptual modelling", "done", {"plan": {"facts": [{"name": "fact_a", "grain": "g"}], "dimensions": []}}),
    ("dbt compile/build/test", "result", {"dbt_results": [{"name": "test.a", "status": "pass"}],
                                          "dbt_explanation": "Built.", "dbt_attempts": [{}]}),
    ("validation and repair", "done", {"model_names": ["fact_a"]}),
    ("analytical interpretation", "start", {"analysis_attempts": []}),
    ("analytical interpretation", "done", {"analysis": {"analyses": [{"title": "Sales", "concept_id": "s"}]}}),
    ("analysis acceptance", "contract_check", {"analysis_results": [{"result_id": "result_00", "rows": 3}]}),
    ("analysis acceptance", "done", {}),
    ("visualisation generation", "start", {"plot_attempts": [], "charts": []}),
    ("visualisation generation", "contract_check", {"charts": [{"result_index": 0, "title": "A", "file": "c.json"}]}),
    ("visualisation generation", "done", {}),
)


def cut(tmp_path, steps, **changes):
    state = {"status": "running", "events": [], "run_dir": str(tmp_path)}
    (tmp_path / "c.json").write_text('{"data": [], "layout": {}}')
    for second, (stage, kind, keys) in enumerate(STEPS[:steps]):
        state["events"].append({"time": f"2026-11-10T02:05:{second:02d}+00:00", "stage": stage, "kind": kind,
                                "message": "I see orders."})
        state.update(keys)
    return {**state, **changes}


def test_cards_are_done_only_when_their_work_is_accepted(tmp_path):
    expected = {0: "waiting waiting waiting waiting waiting", 1: "working working waiting waiting waiting",
                2: "working working waiting waiting waiting", 3: "done working waiting waiting waiting",
                4: "done working waiting waiting waiting", 5: "done done waiting waiting waiting",
                6: "done done working waiting waiting", 7: "done done done waiting waiting",
                8: "done done done working waiting", 9: "done done done working waiting",
                10: "done done done working waiting", 11: "done done done done waiting",
                12: "done done done done working", 13: "done done done done working", 14: "done done done done done"}
    for steps, states in expected.items():
        context = build_context(cut(tmp_path, steps))
        assert [context["data_state"], *(a["state"] for a in context["agents"])] == states.split(), steps
        assert (context["page"], context["inspect_state"]) == ("running", "waiting")


def test_an_unfinished_record_shows_no_content_before_it_exists(tmp_path):
    first = build_context({"status": "running", "events": []})  # no run_dir yet
    assert first["files"] == [] and first["sections"] == []
    for steps in range(len(STEPS) + 1):
        context = build_context(cut(tmp_path, steps))
        assert bool(context["tally"]) == any(cards for _, cards, _ in context["noticed"]) == (steps >= 5), steps
        assert bool(context["built"]) == bool(context["model_svg"]) == (steps >= 7), steps
        assert bool(context["test_line"]) == bool(context["dbt_explanation"]) == (steps >= 7), steps
        assert bool(context["sections"]) == bool(context["questions"]) == (steps >= 11), steps
        assert bool(context["draws"]) == (steps >= 13), steps
        charts = [c for s in context["sections"] for r in s["results"] for c in r["charts"]]
        assert len(charts) == (1 if steps >= 13 else 0), steps
    assert build_context(cut(tmp_path, 4, request="Why?"))["question"] != "Why?"
    assert build_context(cut(tmp_path, 4, request="Why?", status="failed"))["question"] == "Why?"


def test_a_failed_record_marks_only_the_agent_that_stopped(tmp_path):
    state = cut(tmp_path, 6, status="failed")
    state["events"].append({"time": "2026-11-10T02:06:00+00:00", "stage": "dashboard completion",
                            "kind": "failure", "message": "boom"})
    context = build_context(state)
    assert [a["state"] for a in context["agents"]] == ["done", "failed", "waiting", "waiting"]
    assert (context["page"], context["inspect_state"]) == ("failed", "done")
    assert all("boom" not in a["log"] for a in context["agents"][2:])


def test_the_database_stays_closed_until_the_analyst_has_written(tmp_path, monkeypatch):
    opened = []
    def spy(database, schema, name, limit):
        opened.append(schema)
        raise OSError("not a database")
    monkeypatch.setattr("src.ui.static_demo.preview", spy)
    (tmp_path / "modellm.duckdb").touch()
    for steps in range(9):
        build_context(cut(tmp_path, steps))
    build_context(cut(tmp_path, len(STEPS)), database_allowed=False)
    assert opened == []
    build_context(cut(tmp_path, 9))
    assert opened == ["raw"]
    opened.clear()
    build_context(cut(tmp_path, len(STEPS), status="complete"))
    assert opened == ["raw", "analysis"]
    opened.clear()
    build_context(cut(tmp_path, 4, status="failed"))  # the run has ended
    assert opened == ["raw"]


def parts(context):
    return render("cards.html.j2", context) + render("sections.html.j2", context)


def card(html, number):
    return html.split(f'data-part="card-{number}">')[1].split("</article>")[0]


def test_each_state_has_its_own_card(tmp_path):
    working = parts(build_context(cut(tmp_path, 8)))  # the Analyst at work
    done, busy, waiting = card(working, 2), card(working, 3), card(working, 4)
    assert "Agent 2 ✓" in done and 'class="spin"' not in done
    assert 'class="spin"' in busy and '<b class="state">Working</b>' in busy and 'data-since="2026-11-10T02:05:07+00:00"' in busy
    assert 'class="icon"' in waiting and "Waiting" in waiting and 'class="spin"' not in waiting
    failed = card(parts(build_context(cut(tmp_path, 8, status="failed"))), 3)
    assert "badge red" in failed and ">Failed</b>" in failed and 'class="spin"' not in failed and 'class="icon"' in failed
    first = parts(build_context({"status": "running", "events": []}))
    before = parts(build_context({}))
    for html in (first, before):
        assert all('class="icon"' in card(html, number) for number in range(6))
        assert 'class="spin"' not in html and 'role="tabpanel"' not in html
    assert "Waiting" not in before


def test_waiting_cards_cannot_be_opened_and_the_working_one_can(tmp_path):
    import re
    def opened(context):
        return [int(n) for n in re.findall(r'<button type="button" role="tab" id="tab-(\d)"', parts(context))]
    assert opened(build_context({})) == [] and 'role="tab' not in parts(build_context({}))
    running = build_context(cut(tmp_path, 8))
    assert opened(running) == [0, 1, 2, 3]  # the working card too: it leads back to the live section
    html = parts(running)
    for number in (4, 5):
        assert f'role="tab" id="tab-{number}" aria-disabled="true"' in card(html, number)
        assert "tabindex" not in card(html, number) and "<button" not in card(html, number)
    assert opened(build_context(cut(tmp_path, 8, status="failed"))) == [0, 1, 2, 3, 5]
    chosen = parts({**build_context({}), "chosen": ["a.csv", "b.csv"]})
    assert opened({**build_context({}), "chosen": ["a.csv"]}) == []
    assert 'data-remove="a.csv" aria-label="Remove a.csv"' in chosen and "2 related files" in chosen


def test_retries_are_not_on_the_surface_of_a_run(tmp_path):
    state = cut(tmp_path, 8)
    for kind, message in (("repair", "Requesting analysis correction 1/2"), ("failure", "Attempt 1: Analysis 1 failed"),
                          ("start", "Validating and registering analysis attempt 2"), ("start", "Running the accepted queries")):
        state["events"].append({"time": "2026-11-10T02:05:30+00:00", "stage": "analysis acceptance", "kind": kind,
                                "message": message})
    html = parts(build_context(state))
    assert "Running the accepted queries" in html and "Analyst is working" in html
    # The finished dbt section keeps the demo's own "passed ... on the first attempt"; the rest is what is new.
    surface = render("cards.html.j2", build_context(state)) + html.split('data-key="now"')[1].split("</pre>")[0]
    assert not any(word in surface.lower() for word in ("attempt", "repair", "correction", "retry", "↻"))


def test_unfinished_parts_show_nothing_that_reads_as_a_result(tmp_path):
    for steps in range(len(STEPS) + 1):
        for status in ("running", "failed"):
            html = parts(build_context(cut(tmp_path, steps, status=status)))
            for words in ("0 related files", "<b>0</b> results", "Unavailable", "No analysis sections", "No accepted", "Draws 0 ",
                          "Answers 0 ", "drawing 0 "):
                assert words not in html, (steps, status, words)


def test_file_names_log_text_and_errors_are_escaped_in_the_new_parts(tmp_path):
    name = '"><img src=x onerror=alert(1)>.csv'
    listed = parts({**build_context({}), "chosen": [name]})
    state = cut(tmp_path, 8)
    state["events"][-1]["message"] = SCRIPT
    state["events"][-1]["kind"] = "tool_call"
    working = parts(build_context(state))
    broken = parts(build_context({**state, "status": "failed", "error": f"{SCRIPT} in /home/someone/x"}))
    for html in (listed, working, broken):
        assert "<script" not in html and "<img" not in html
    assert "&lt;img" in listed and "&lt;script&gt;" in working
    assert "&lt;script&gt;" in broken and "Technical detail" in broken and "/home/someone" not in broken
    assert "The Analyst stopped" in broken and "stopped while the Analyst" in broken


def test_a_failed_page_shows_the_error_without_its_repair_count(tmp_path):
    error = "RuntimeError: dbt validation failed after 2 repairs: Compilation Error in model fact_orders"
    state = cut(tmp_path, 8, status="failed", error=error)
    assert build_context(state)["error"] == "RuntimeError: dbt validation failed: Compilation Error in model fact_orders"
    assert state["error"] == error  # the record, which Inspect's app part prints, keeps the full text


def page_references(page: str) -> list[tuple[str, str, str]]:
    """Every attribute of the page's elements that can name something to load or open."""
    from html.parser import HTMLParser
    found = []

    class Parser(HTMLParser):
        def handle_starttag(self, tag, attrs):
            found.extend((tag, name, value) for name, value in attrs
                         if name in ("src", "href", "srcset", "action", "poster", "data") or
                         (value or "").startswith(("http:", "https:", "//")))

    Parser().feed(page)
    return found


@pytest.mark.parametrize("status", ["complete", "failed"])
def test_the_single_file_holds_everything_it_needs_and_no_local_paths(tmp_path, status):
    import re

    import plotly.graph_objects as go
    # A run that failed after its analyses were accepted still has them, and their charts, to draw.
    accepted = {"time": "2026-11-10T02:05:30+00:00", "stage": "analysis acceptance", "kind": "done", "message": "ok"}
    refusal = "User: arn:aws:sts::123456789012:assumed-role/task/x is not authorised"
    failure = {**accepted, "kind": "failure", "message": refusal}
    run = result_run(tmp_path, status=status, events=[*record()["events"], failure, accepted], error=refusal)
    (run / "chart_0_0.json").write_text(go.Figure(go.Bar(x=["/home/me/a.csv", "</script><!--<script>"], y=[1, 2]))
                                        .to_json())
    page = single_file({**json.loads((run / "result.json").read_text()), "run_dir": str(run)})
    # Ordinary links and the page's own anchors only: nothing is loaded from beside the file or from the web.
    assert all(tag == "a" for tag, _, value in page_references(page))
    assert "@import" not in page and all(u.startswith("data:") for u in re.findall(r'url\("([^"]+)"\)', page))
    held = re.search(r'<script type="application/json" id="ff-files">(.*?)</script>', page, re.S)[1]
    files = json.loads(held)
    assert "<" not in held and "chart-0-0.json" in files and "</script><!--<script>" in files["chart-0-0.json"]
    assert "SIL OPEN FONT LICENSE" in page and "data:font/woff2;base64," in page
    # Without the font and Plotly, whose own contents are not the run's.
    from plotly.offline import get_plotlyjs
    own = re.sub(r"base64,[A-Za-z0-9+/=]+", "", page.replace(get_plotlyjs(), "PLOTLY"))
    # The script that lets maps draw from disk runs before Plotly.
    assert own.index("window.Blob = class") < own.index("PLOTLY")
    assert "PLOTLY" in own and OWNER not in own and "release_settings" not in own
    assert "123456789012" not in page
    assert not re.search(r"/(home|Users|tmp|var|mnt)/", own) and str(tmp_path) not in own


def test_the_single_file_is_refused_without_a_finished_run_and_its_folder(tmp_path):
    with pytest.raises(ValueError, match="finished"):
        single_file({**record("running"), "run_dir": str(tmp_path)})
    with pytest.raises(ValueError, match="folder"):
        single_file({**record(), "run_dir": str(tmp_path / "gone")})
