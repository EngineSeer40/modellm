import json

import pytest

from src.ui.static_demo import export, markdown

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
    assert "A saved run from 10 November 2026." in html and "Open this run's trace" in html
    assert "<title>" in html and 'property="og:title"' in html


def test_record_text_is_escaped(tmp_path):
    html = (export_record(tmp_path) / "index.html").read_text()
    assert SCRIPT not in html and "&lt;script&gt;alert(1)&lt;/script&gt;" in html
    assert html.count("<script") == 1  # the page's own script tag
    assert "<script" not in str(markdown("**<script>x</script>**"))


def test_no_private_strings_in_output(tmp_path):
    out = export_record(tmp_path)
    for name in ("index.html", "style.css", "app.js"):
        text = (out / name).read_text()
        assert "/home/" not in text and "run_dir" not in text and OWNER not in text and "someone" not in text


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
    assert {"style.css", "app.js", "source-sans.woff2"} <= refs
    assert all((out / ref).is_file() for ref in refs)
    assert (out / "source-sans-OFL.txt").is_file() and (out / "preview.png").is_file()
    assert 'content="https://factflow.blaym.io/preview.png"' in html and "map.style" not in (out / "app.js").read_text()
