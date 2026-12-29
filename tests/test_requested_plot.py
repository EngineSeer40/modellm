"""The Analyst states the requested plot; rows that cannot draw it are returned with facts."""

import json
import threading
import time
from types import SimpleNamespace

import duckdb
import pandas as pd
import pytest
from opentelemetry import trace

from src import agents, telemetry, visualisation
from src.analysis import checked_plan_schema
from src.config import ReleaseSettings, use_settings
from src.core.contracts import (AcceptedAnalysisResult, AnalyticalPlan, AnalysisSpec, ConceptualPlan,
                                QueryDefinition, ResultFilter, SharedQualification)
from src.execution import use_budget
from src.tools.analysis_tools import DuckDBAnalysisTools
from src.visualisation import PLOT_GUIDES, describe_plot_rows, plot_capabilities
from local_model import LocalModel
from test_telemetry import spans  # noqa: F401 (in-memory exporter fixture)

# A regular 3 x 3 layout whose recorded x positions are each slightly off.
OFFSET = "SELECT a * 10 + b * 0.1 AS x, b * 10 AS y, a + b AS z FROM fact_points"
ALIGNED = "SELECT round((a * 10 + b * 0.1) / 10) * 10 AS x, b * 10 AS y, a + b AS z FROM fact_points"


@pytest.fixture
def database(tmp_path):
    path = tmp_path / "models.duckdb"
    with duckdb.connect(str(path)) as con:
        con.execute("CREATE TABLE fact_points AS SELECT a, b FROM range(3) t(a), range(3) u(b)")
    return path


def spec(sql, *, plot="contour", columns=None, unmet=None, query=None, **fields):
    return AnalysisSpec(
        title="Readings", question="Where are readings high?", concept_id="readings",
        population_definition="All records", observation_rule=None, rationale="Recorded values",
        grain="one row per point", dimensions=[], measures=[], visualisation_goal="Show the surface",
        query=query or QueryDefinition(sql=sql),
        requested_plot={"plot": plot, "columns": columns or {"x": "x", "y": "y", "z": "z"}, "unmet": unmet},
        **fields)


def plan(*analyses, qualifications=()):
    return AnalyticalPlan(analyses=list(analyses), qualifications=list(qualifications), warnings=[])


def check(database, proposal, *, schema=None, max_charts=4):
    schema = schema or checked_plan_schema(database, ["fact_points"], max_charts)
    return schema.model_validate(proposal.model_dump())


def test_offsets_are_returned_with_facts_and_aligned_points_accepted(database, monkeypatch):
    import strands.models

    instances = []
    submissions = [("AnalyticalPlan", plan(spec(sql)).model_dump()) for sql in (OFFSET, ALIGNED)]

    class FakeBedrockModel(LocalModel):
        def __init__(self, **kwargs):
            super().__init__(submissions)
            self.client = SimpleNamespace(meta=SimpleNamespace(region_name=kwargs["region_name"]))
            instances.append(self)

    monkeypatch.setattr(strands.models, "BedrockModel", FakeBedrockModel)
    conceptual = ConceptualPlan(business_processes=[], dimensions=[], facts=[], assumptions=[],
                                unresolved_questions=[])
    settings = ReleaseSettings(max_model_calls=4)
    with use_settings(settings), use_budget(settings) as budget:
        accepted = agents.analyse("Draw a contour", conceptual, {"fact_points": {}}, {},
                                  lambda *event: None, database)
        assert budget.calls == 2
    assert accepted.analyses[0].query.sql == ALIGNED
    returned = json.dumps(instances[0].requests[1])
    assert "0 of 9 rows are in a complete cell." in returned
    assert "9 distinct x, 3 distinct y." in returned
    assert "Set requested_plot.unmet only if these facts" in returned


# Casting the recorded value fails, and DuckDB's message quotes it.
UNREADABLE = "SELECT CAST(name AS INTEGER) AS x, 1 AS y, 1 AS z FROM fact_secrets"
VARIANTS = "SELECT a AS x, b AS y, a + b AS z, a AS reading_set FROM fact_points"


@pytest.mark.parametrize("proposals, marks", [
    pytest.param([plan(spec(OFFSET))] * 3,
                 ["objected=1", "objected=1", "skipped:objections_used=1"], id="objections"),
    pytest.param([plan(spec(ALIGNED), spec(OFFSET, unmet="Irregular"))],
                 ["passed=1, skipped:unmet=1"], id="passed-and-unmet"),
    pytest.param([plan(spec(UNREADABLE))], ["skipped:check_failed:ConversionException=1"], id="check-failed"),
    pytest.param([plan(spec(VARIANTS, variant_field="reading_set"))],
                 ["skipped:too_many_charts=1"], id="too-many-charts"),
    pytest.param([plan(spec(OFFSET).model_copy(update={"requested_plot": None}))],
                 ["none_requested"], id="none-requested"),
    pytest.param([plan(spec(OFFSET), spec(UNREADABLE)), plan(spec(ALIGNED))],
                 ["objected=1, skipped:check_failed:ConversionException=1", "passed=1"], id="mixed"),
    pytest.param([plan(spec(OFFSET))] * 3, [], id="recording-fails"),
])
def test_trace_says_what_the_plot_check_did(database, spans, monkeypatch, proposals, marks):
    with duckdb.connect(str(database)) as con:
        con.execute("CREATE TABLE fact_secrets AS SELECT 'uploaded-secret' AS name")
    submissions = [("AnalyticalPlan", proposal.model_dump()) for proposal in proposals]
    if not marks:
        def broken(outcomes):
            raise RuntimeError("recording broke")
        monkeypatch.setattr(telemetry, "Counter", broken)
    models = []

    class FakeBedrockModel(LocalModel):
        def __init__(self, **kwargs):
            super().__init__(submissions)
            self.client = SimpleNamespace(meta=SimpleNamespace(region_name=kwargs["region_name"]))
            models.append(self)

    monkeypatch.setattr("strands.models.BedrockModel", FakeBedrockModel)
    conceptual = ConceptualPlan(business_processes=[], dimensions=[], facts=[], assumptions=[],
                                unresolved_questions=[])
    settings = ReleaseSettings(max_model_calls=4, max_charts=1)
    with use_settings(settings), use_budget(settings), \
            telemetry.stage_span("test-run", "analytical interpretation", attempt=2) as attributes:
        accepted = agents.analyse("Draw a contour", conceptual, {"fact_points": {}, "fact_secrets": {}}, {},
                                  lambda *event: None, database, trace_attributes=attributes)
    with trace.get_tracer(__name__).start_as_current_span("revalidation"):
        type(accepted).model_validate(accepted)

    # Every submission was used, so each objection still reached the Analyst.
    assert len(models[0].requests) == len(proposals)
    finished = {span.context.span_id: span for span in spans.get_finished_spans()}
    stage = next(span for span in finished.values() if span.name == "analytical interpretation")
    marked = [span for span in finished.values()
              if any(key.startswith("modellm.requested_plot_check") for key in span.attributes)]
    assert [span.name for span in marked] == ["execute_tool AnalyticalPlan"] * len(marks)
    assert [span.attributes["modellm.requested_plot_check"] for span in marked] == marks
    for span in marked:
        assert span.attributes["modellm.attempt"] == 2 and telemetry._export_span(span)
        above = span
        while above.parent and above is not stage:
            above = finished[above.parent.span_id]
        assert above is stage
    assert "uploaded-secret" not in "".join(span.attributes["modellm.requested_plot_check"] for span in marked)


def test_grid_with_gaps_is_not_refused(database):
    check(database, plan(spec("SELECT a AS x, b AS y, a + b AS z FROM fact_points WHERE a <> 2 OR b <> 2")))


def test_unmet_rows_are_accepted_on_first_submission(database):
    check(database, plan(spec(OFFSET, unmet="Positions are irregular")))


def test_third_identical_plan_is_accepted_after_two_objections(database):
    schema = checked_plan_schema(database, ["fact_points"], 4)
    for _ in range(2):
        with pytest.raises(ValueError, match="complete cell"):
            check(database, plan(spec(OFFSET)), schema=schema)
    check(database, plan(spec(OFFSET)), schema=schema)


def test_each_variant_is_tested_as_its_own_figure(database):
    sql = ("SELECT a AS x, b AS y, a + b AS z, 1 AS reading_set FROM fact_points UNION ALL "
           "SELECT a, b, a - b, NULL FROM fact_points")
    check(database, plan(spec(sql, variant_field="reading_set")))
    with pytest.raises(ValueError, match="rows share a node"):
        check(database, plan(spec(sql)))
    uneven = f"{sql} WHERE a = b"
    with pytest.raises(ValueError, match="reading_set = null"):
        check(database, plan(spec(uneven, variant_field="reading_set")))


def test_no_chart_limit_still_tests_every_variant(database):
    sql = ("SELECT a AS x, b AS y, a + b AS z, 1 AS reading_set FROM fact_points UNION ALL "
           "SELECT a, a, a, 2 FROM fact_points")
    proposal = plan(spec(sql, variant_field="reading_set"))
    check(database, proposal, max_charts=1)  # Too many figures: left to acceptance.
    with pytest.raises(ValueError, match="reading_set = 2"):
        check(database, proposal, max_charts=None)
    with use_settings(ReleaseSettings(max_charts=None)):
        facts = DuckDBAnalysisTools(database, ["fact_points"]).plot_guide(
            "contour", sql, {"x": "x", "y": "y", "z": "z"}, variant_field="reading_set")["your_rows"]
    assert "(reading_set = 2)" in facts


def test_qualified_query_is_tested_through_its_qualification(database):
    qualification = SharedQualification(qualification_id="points", grain="one row per point",
        population_definition="All points", sql=OFFSET)
    query = QueryDefinition(qualification_id="points",
                            sql="SELECT * FROM __modellm_population")
    with pytest.raises(ValueError, match="0 of 9 rows"):
        check(database, plan(spec("", query=query), qualifications=[qualification]))


def test_broken_sql_is_left_to_acceptance(database):
    check(database, plan(spec("SELECT missing FROM fact_points")))


def test_facts_describe_what_the_plot_makes_of_the_rows():
    metres = pd.DataFrame({"north": [6_200_000.0, 6_200_100.0], "east": [500_000.0, 500_100.0]})
    facts, drawable = describe_plot_rows(metres, "scatter_map", {"lat": "north", "lon": "east"})
    assert drawable and "0 of 2 points fall on the globe." in facts
    assert "lat runs 6,200,000.0 to 6,200,100.0, lon 500,000.0 to 500,100.0." in facts
    degrees = pd.DataFrame({"north": [51.5, None], "east": [-0.1, 0.2]})
    assert "1 of 2 points" in describe_plot_rows(degrees, "scatter_map", {"lat": "north", "lon": "east"})[0]
    words = pd.DataFrame({"north": ["a"], "east": ["b"]})
    assert "0 of 1 points" in describe_plot_rows(words, "scatter_map", {"lat": "north", "lon": "east"})[0]

    frame = pd.DataFrame({"group": ["new", "old", "new"], "band": ["low", "low", "high"],
                          "level": [1.0, 2.0, 3.0], "count": [5, 6, 7]})
    bins = {"x": "group", "y": "band"}
    assert "Each bin shows the sum of level." in describe_plot_rows(frame, "density_heatmap", {**bins, "z": "level"})[0]
    assert "Each bin shows the number of rows." in describe_plot_rows(frame, "density_heatmap", bins)[0]
    split = describe_plot_rows(frame, "line", {"x": "level", "y": "count", "color": "group", "hover_data": "band"})[0]
    assert "2 separate series." in split and "Only in hover: band." in split
    assert "series" not in describe_plot_rows(frame, "line", {"x": "level", "y": "count"})[0]
    cells = describe_plot_rows(frame, "heatmap", {"x": "group", "y": "band", "z": "level"})[0]
    assert "3 of 4 cells are filled. x runs: new, old. y runs: low, high." in cells
    assert "Not shown: count." in cells
    facts, drawable = describe_plot_rows(frame, "line", {"x": "absent"})
    assert not drawable and "The renderer cannot draw this plot from these rows:" in facts


def test_scattered_contour_facts_build_no_dense_grid(monkeypatch):
    frame = pd.DataFrame({"x": range(20_000), "y": range(20_000), "z": 1.0})

    def pivot(*args, **kwargs):
        raise AssertionError("dense grid built")

    monkeypatch.setattr(pd.DataFrame, "pivot", pivot)
    facts, drawable = describe_plot_rows(frame, "contour", {"x": "x", "y": "y", "z": "z"})
    assert not drawable and "0 of 20,000 rows are in a complete cell." in facts


def test_guides_name_real_plots_and_the_field_is_optional():
    assert set(PLOT_GUIDES) <= set(plot_capabilities())
    proposal = plan(spec(OFFSET)).model_dump()
    del proposal["analyses"][0]["requested_plot"]
    assert AnalyticalPlan.model_validate(proposal).analyses[0].requested_plot is None


def test_large_scattered_heatmap_is_not_rendered(database, monkeypatch):
    def pivot(*args, **kwargs):
        raise AssertionError("dense grid built")

    with duckdb.connect(str(database)) as con:
        con.execute("CREATE OR REPLACE TABLE fact_points AS SELECT range AS a FROM range(2300)")
    monkeypatch.setattr(pd.DataFrame, "pivot", pivot)
    sql = "SELECT a AS x, a AS y, 1 AS z FROM fact_points"
    check(database, plan(spec(sql, plot="heatmap")))
    with pytest.raises(ValueError, match="0 of 2,300 rows"):
        check(database, plan(spec(sql)))


def test_analyst_guide_with_and_without_sql(database):
    tools = DuckDBAnalysisTools(database, ["fact_points"])
    columns = {"x": "x", "y": "y", "z": "z"}
    assert "your_rows" not in tools.plot_guide(plot="contour")
    assert "0 of 9 rows are in a complete cell." in tools.plot_guide("contour", OFFSET, columns)["your_rows"]
    qualified = tools.plot_guide("contour", "SELECT * FROM __modellm_population", columns,
                                 qualification_sql=ALIGNED)
    assert "9 of 9 rows are in a complete cell." in qualified["your_rows"]
    # imshow takes no columns; the check describes it, so the tool must too.
    assert tools.plot_guide("imshow", "SELECT a, b FROM fact_points", {})["your_rows"].startswith("9 rows.")
    assert tools.plot_guide("bar")["guidance"] == "No additional guidance."
    with pytest.raises(ValueError, match="available_plots"):
        tools.plot_guide("surface_of_nothing")


def test_both_agents_get_the_guide_over_their_own_rows(database, monkeypatch):
    captured = []

    def fake_invoke(prompt, schema, *args, tools, **kwargs):
        captured.append((prompt, {item.tool_name: item for item in tools}))

    monkeypatch.setattr(agents, "invoke", fake_invoke)
    conceptual = ConceptualPlan(business_processes=[], dimensions=[], facts=[], assumptions=[],
                                unresolved_questions=[])
    agents.analyse("Draw a contour", conceptual, {"fact_points": {}}, {}, lambda *event: None, database)
    requested = spec(ALIGNED)
    result = AcceptedAnalysisResult(result_id="result_00", relation='analysis."result_00"', row_count=3,
                                    columns={"x": "DOUBLE", "group": "VARCHAR"}, profile=[])
    frame = pd.DataFrame({"x": [1, 2, 3], "group": ["a", "a", "b"]})
    agents.plot(requested, result, lambda *event: None, database,
                [ResultFilter(field="group", operator="eq", values=["a"])],
                original_request="Draw a contour", frame=frame)
    (_, analyst), (prompt, plotter) = captured
    assert "plot_guide" in analyst and "plot_guide" in plotter
    payload = json.loads(prompt[1]["text"])
    assert payload["analytical_result"]["requested_plot"] == requested.requested_plot.model_dump()
    assert plotter["plot_guide"]("histogram", {"x": "x"})["your_rows"].startswith("2 rows.")


def test_two_descriptions_never_render_at_the_same_time(monkeypatch):
    active, overlaps = [], []

    def render(frame, plot, title, selection):
        active.append(None)
        overlaps.append(len(active) > 1)
        time.sleep(0.05)
        active.pop()
        return SimpleNamespace(data=[])

    monkeypatch.setattr(visualisation, "render_plot", render)
    frame = pd.DataFrame({"x": [1, 2], "y": [3, 4]})
    threads = [threading.Thread(target=describe_plot_rows, args=(frame, "line", {"x": "x", "y": "y"}))
               for _ in range(2)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    assert overlaps == [False, False]
