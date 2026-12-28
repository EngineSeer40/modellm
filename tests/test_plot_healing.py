"""Plot failures stay local; execution and storage failures remain visible."""

import json
from copy import deepcopy
from types import SimpleNamespace

import duckdb
import pandas as pd
import plotly.graph_objects as go
import pytest
from pydantic import ValidationError

from src import agents
from src.agent_runtime import InvocationLimitError
from src.config import ReleaseSettings, use_settings
from src.execution import RunBudgetExceededError
from src.execution import use_budget
from src.core.contracts import AcceptedAnalysisResult, AnalysisSpec, PlottingPlan, QueryDefinition, upgrade_record
from src.run import RunRecord
from src.ui.story import analysis_sections
from src.workflow import _render_visualisations, completion_message
from src.workspace import RunWorkspace
from src.visualisation import accepted_result_plot_schema, render_plot
from local_model import LocalModel


@pytest.fixture
def plot_case(tmp_path):
    workspace = RunWorkspace.create(tmp_path / 'runs')
    record = RunRecord(workspace, {'run_id': workspace.run_id, 'run_dir': str(workspace.run_dir),
        'status': 'running', 'request': 'Explore the readings', 'events': []})
    accepted = []
    with duckdb.connect(str(workspace.database)) as con:
        con.execute('CREATE SCHEMA analysis')
        for index in range(3):
            relation = f'analysis.result_{index:02d}'
            con.execute(f'CREATE TABLE {relation} AS SELECT 1 AS position, 10.0 AS reading')
            spec = AnalysisSpec(title=f'Readings {index}', question='What readings were recorded?',
                concept_id='readings', population_definition='All records', observation_rule=None,
                rationale='Explore recorded values', grain='one row per record', dimensions=[], measures=[],
                visualisation_goal='Show the readings', query=QueryDefinition(sql='SELECT 1'))
            result = AcceptedAnalysisResult(result_id=f'result_{index:02d}', relation=relation,
                row_count=1, columns={'position': 'INTEGER', 'reading': 'DECIMAL(3,1)'}, profile=[])
            accepted.append((spec, result))
    return SimpleNamespace(record=record, accepted=accepted)


@pytest.mark.parametrize('failure', ['limit', 'encoding'])
def test_failed_chart_is_skipped_between_successful_charts(plot_case, monkeypatch, failure):
    calls = []

    def plot(spec, *args, **kwargs):
        calls.append(spec.title)
        if spec.title == 'Readings 1':
            if failure == 'limit':
                raise InvocationLimitError('seven plotting turns exhausted')
            return PlottingPlan(function='unsupported', columns={}, options={})
        return PlottingPlan(function='scatter', columns={'x': 'position', 'y': 'reading'}, options={})

    monkeypatch.setattr(agents, 'plot', plot)
    with use_settings(ReleaseSettings(max_charts=2)):
        _render_visualisations(plot_case.record, plot_case.accepted, frozenset())
    state = plot_case.record.state
    assert calls == ['Readings 0', 'Readings 1', 'Readings 2']
    assert [item['status'] for item in state['plot_attempts']] == ['accepted', 'skipped', 'accepted']
    assert [chart['result_index'] for chart in state['charts']] == [0, 2]
    assert all(chart['concept_id'] == 'readings' for chart in state['charts'])
    assert all((plot_case.record.workspace.run_dir / chart['file']).exists() for chart in state['charts'])


@pytest.mark.parametrize('error', [RunBudgetExceededError('Internal model calls exceeds configured limit'),
    RunBudgetExceededError('Reported model cost budget exhausted'),
    TimeoutError('Provider connection timed out')])
def test_budget_and_transport_errors_preserve_completed_plotting(plot_case, monkeypatch, error):
    calls = []

    def fail(*args, **kwargs):
        calls.append(1)
        raise error
    monkeypatch.setattr(agents, 'plot', fail)
    _render_visualisations(plot_case.record, plot_case.accepted, frozenset())
    state = plot_case.record.state
    assert len(calls) == (1 if isinstance(error, RunBudgetExceededError) else len(plot_case.accepted))
    assert len(state['plot_attempts']) == len(plot_case.accepted)
    assert completion_message(state) == 'Dashboard is ready, but all 3 charts are missing'
    assert all(attempt['status'] == 'skipped' and str(error) in attempt['error']
               for attempt in state['plot_attempts'])
    assert state['events'][-1]['kind'] == 'done'


# The SDK wraps a budget error raised on a chart's later model turn, so the next chart is tried and stops at once.
@pytest.mark.parametrize('wrapped', [False, True])
def test_budget_ending_after_the_first_chart_records_every_undrawn_one(plot_case, monkeypatch, wrapped):
    from strands.types.exceptions import EventLoopException

    spec, result = plot_case.accepted[0]
    empty = (spec.model_copy(update={'title': 'No readings'}), result.model_copy(update={'row_count': 0}))
    accepted = [*plot_case.accepted, empty]
    budget = RunBudgetExceededError('Reported model cost budget exhausted')
    calls = []

    def plot(spec, *args, **kwargs):
        calls.append(spec.title)
        if len(calls) == 1:
            return PlottingPlan(function='scatter', columns={'x': 'position', 'y': 'reading'}, options={})
        if wrapped and len(calls) == 2:
            raise EventLoopException(budget)
        raise budget
    monkeypatch.setattr(agents, 'plot', plot)
    _render_visualisations(plot_case.record, accepted, frozenset())
    state = plot_case.record.state
    assert calls == ['Readings 0', 'Readings 1', 'Readings 2'][:3 if wrapped else 2]
    assert [(a['title'], a['status']) for a in state['plot_attempts']] == [
        ('Readings 0', 'accepted'), ('Readings 1', 'skipped'), ('Readings 2', 'skipped'),
        ('No readings', 'empty_result')]
    first, later = state['plot_attempts'][1:3]
    assert first.keys() == later.keys()
    assert (later['result_index'], later['concept_id'], later['relation'], later['plot'],
            later['presentation_selection']) == (2, 'readings', 'analysis.result_02', None, [])
    assert str(budget) in first['error'] and str(budget) in later['error']
    assert [chart['result_index'] for chart in state['charts']] == [0, 3]
    assert completion_message(state) == 'Dashboard is ready, but 2 of 4 charts are missing'
    remaining = [e['detail'] for e in state['events'] if e['message'].startswith('Skipped')]
    assert remaining == ([] if wrapped else [{'titles': ['Readings 2']}])
    [section] = analysis_sections({**state, 'status': 'complete',
                                   'analysis': {'analyses': [s.model_dump() for s, _ in accepted]}})
    assert [a['title'] for r in section['results'] for a in r['skipped']] == ['Readings 1', 'Readings 2']


def test_provider_failure_with_unknown_usage_does_not_block_remaining_charts(plot_case, monkeypatch):
    import strands.models

    instances = []

    class FakeBedrockModel(LocalModel):
        def __init__(self, **kwargs):
            super().__init__([('AcceptedResultPlottingPlan', {
                'function': 'scatter', 'columns': {'x': 'position', 'y': 'reading'},
                'options': {},
            })])
            self.client = SimpleNamespace(meta=SimpleNamespace(region_name=kwargs['region_name']))
            instances.append(self)

        async def stream(self, *args, **kwargs):
            if instances.index(self) == 0:
                raise RuntimeError('Bedrock is unable to process your request')
            async for event in super().stream(*args, **kwargs):
                yield event

    monkeypatch.setattr(strands.models, 'BedrockModel', FakeBedrockModel)
    settings = ReleaseSettings(max_cost_usd=2, max_model_calls=10)
    with use_settings(settings), use_budget(settings) as budget:
        _render_visualisations(plot_case.record, plot_case.accepted, frozenset())
        assert budget.usage_unknown
        assert budget.calls == 3
        assert budget.cost > 0
        # Other stages retain their strict missing-usage guard.
        with pytest.raises(RunBudgetExceededError, match='usage or pricing'):
            budget.before_model()
    state = plot_case.record.state
    assert [attempt['status'] for attempt in state['plot_attempts']] == ['skipped', 'accepted', 'accepted']
    assert [chart['result_index'] for chart in state['charts']] == [1, 2]
    assert all((plot_case.record.workspace.run_dir / chart['file']).exists() for chart in state['charts'])


def test_artifact_write_failure_is_not_skipped(plot_case, monkeypatch):
    monkeypatch.setattr(agents, 'plot', lambda *a, **kw: PlottingPlan(function='scatter',
        columns={'x': 'position', 'y': 'reading'}, options={}))
    def fail(*args, **kwargs):
        raise OSError('Artifact storage unavailable')
    monkeypatch.setattr(go.Figure, 'write_json', fail)
    with pytest.raises(OSError, match='Artifact storage unavailable'):
        _render_visualisations(plot_case.record, plot_case.accepted, frozenset())
    assert not plot_case.record.state['plot_attempts']


@pytest.mark.parametrize('function', ['bar', 'line'])
def test_nonempty_wide_plot_must_draw_traces(function):
    frame = pd.DataFrame({'position': [1, 2, 3], 'group': ['A', 'A', 'B'],
                          'first': [2, 3, 4], 'second': [5, 6, 7]})
    result = AcceptedAnalysisResult(result_id='result_00', relation='analysis."result_00"',
                                    row_count=3, columns={name: str(dtype)
                                                          for name, dtype in frame.dtypes.items()}, profile=[])
    schema = accepted_result_plot_schema(result, frame=frame)
    bad = {'function': function, 'columns': {'x': 'position', 'y': ['first', 'second'],
            'color': 'group', 'hover_data': ['first', 'second']}, 'options': {}}
    with pytest.raises(ValidationError, match='no traces'):
        schema.model_validate(bad)
    corrected = {**bad, 'columns': {key: value for key, value in bad['columns'].items()
                                   if key != 'hover_data'}}
    assert schema.model_validate(corrected).function == function


def test_one_correction_receives_all_unsupported_options():
    frame = pd.DataFrame({'position': [1, 2], 'reading': [4.0, 5.0]})
    result = AcceptedAnalysisResult(result_id='result_00', relation='analysis.result_00',
        row_count=2, columns={'position': 'INTEGER', 'reading': 'DOUBLE'}, profile=[])
    schema = accepted_result_plot_schema(result, frame=frame)
    proposal = {'function': 'scatter', 'columns': {'x': 'position', 'y': 'reading'},
                'options': {'size_max': 15, 'title': 'Readings', 'color_continuous_scale': 'Viridis'}}
    with pytest.raises(ValidationError) as error:
        schema.model_validate(proposal)
    feedback = str(error.value)
    assert all(key in feedback for key in proposal['options'])
    assert schema.model_validate({**proposal, 'options': {}}).columns == proposal['columns']


def test_each_variant_chart_draws_only_its_rows_and_records_its_filter(plot_case, monkeypatch):
    with duckdb.connect(str(plot_case.record.workspace.database)) as con:
        con.execute("CREATE TABLE analysis.banded AS SELECT * FROM (VALUES "
                    "('a', 'low', 'first'), ('b', 'low', 'second'), ('c', 'high', 'third'), "
                    "(NULL, 'fourth', 'unmarked'), ('d', NULL, 'fifth')) AS t(name, band, note)")
        con.execute("CREATE TABLE analysis.readings AS SELECT name, note AS code, band FROM analysis.banded "
                    "WHERE name IS NOT NULL")
    spec = plot_case.accepted[0][0].model_copy(update={'title': 'Banded', 'variant_field': 'band'})
    result = AcceptedAnalysisResult(result_id='result_00', relation='analysis.readings', row_count=4,
        columns={'name': 'VARCHAR', 'code': 'VARCHAR', 'band': 'VARCHAR'}, profile=[])
    monkeypatch.setattr(agents, 'plot', lambda *a, **kw: PlottingPlan(
        function='scatter', columns={'x': 'name', 'y': 'code'}, options={}))
    _render_visualisations(plot_case.record, [(spec, result)], frozenset())
    state = plot_case.record.state
    drawn = {}
    for chart, attempt in zip(state['charts'], state['plot_attempts'], strict=True):
        data = json.loads((plot_case.record.workspace.run_dir / chart['file']).read_text())['data']
        points = sorted(pair for trace in data for pair in zip(trace['x'], trace['y']))
        assert attempt['status'] == 'accepted' and 'filters' not in attempt['plot']
        drawn[chart['title']] = (points, attempt['presentation_selection'])
    assert drawn == {
        'Banded — high': ([('c', 'third')], [{'field': 'band', 'operator': 'eq', 'values': ['high']}]),
        'Banded — low': ([('a', 'first'), ('b', 'second')], [{'field': 'band', 'operator': 'eq', 'values': ['low']}]),
        'Banded — Unspecified representation': ([('d', 'fifth')], [{'field': 'band', 'operator': 'is_null', 'values': []}]),
    }
    rendered = [e for e in state['events'] if e['message'].startswith('Rendered Banded')]
    assert [e['detail']['filters'] for e in rendered] == [a['presentation_selection'] for a in state['plot_attempts']]
    # An event has a recorded plan's shape; converting a record in today's shape keeps it.
    assert upgrade_record(state) == state


def test_the_renderer_needs_the_selection():
    frame = pd.DataFrame({'position': [1], 'reading': [2.0]})
    plot = PlottingPlan(function='scatter', columns={'x': 'position', 'y': 'reading'}, options={})
    with pytest.raises(TypeError, match='selection'):
        render_plot(frame, plot, 'Readings')


def test_recorded_plotting_plans_convert_with_their_filter_kept():
    chosen = [{'field': 'band', 'operator': 'eq', 'values': ['low']}]
    plan = {'function': 'bar', 'columns': {'x': 'name'}, 'filters': chosen, 'options': {}}
    record = {'plot_specs': [plan],
              'plot_attempts': [{'status': 'accepted', 'plot': plan},
                                {'status': 'skipped', 'plot': plan, 'presentation_selection': chosen},
                                {'status': 'skipped', 'plot': None, 'presentation_selection': chosen}],
              'evidence': [{'kind': 'rows', 'fields': ['name'], 'filters': chosen}]}
    record = json.loads(json.dumps(record))
    original = deepcopy(record)
    converted = upgrade_record(record)
    assert record == original
    assert upgrade_record(converted) == converted
    today = {'function': 'bar', 'columns': {'x': 'name'}, 'options': {}}
    assert converted['plot_specs'] == [today]
    assert converted['plot_attempts'] == [
        {'status': 'accepted', 'plot': today, 'presentation_selection': chosen},
        {'status': 'skipped', 'plot': today, 'presentation_selection': chosen},
        {'status': 'skipped', 'plot': None, 'presentation_selection': chosen}]
    assert converted['evidence'] == original['evidence']
    PlottingPlan.model_validate(converted['plot_attempts'][0]['plot'])
