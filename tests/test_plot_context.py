"""Plot selection should receive result meaning and statistics, not sample rows."""
import json
import pandas as pd
import pytest
from pydantic import ValidationError
from strands.tools.structured_output.structured_output_tool import StructuredOutputTool
from src import agents
from src.visualisation import accepted_result_plot_schema, describe_plot_rows, plot_capabilities, plot_descriptions
from src.core.contracts import AcceptedAnalysisResult, AnalyticalPlan, AnalysisDimension, AnalysisMeasure, AnalysisSpec, PlottingPlan, ResultColumnProfile, QueryDefinition, registered_plot_templates

def test_plot_prompt_uses_result_profile_and_semantics_without_sample_rows(monkeypatch, tmp_path):
    spec = AnalysisSpec(title='Daily cohort events', concept_id='events_by_cohort', population_definition='Recorded events', question='How do events vary by day and cohort?', rationale='Compare the recorded event counts at daily cohort grain.', grain='one row per day and cohort', dimensions=[AnalysisDimension(field='event_day', semantic_type='temporal', description='Event date'), AnalysisDimension(field='cohort', semantic_type='categorical', description='Cohort')], measures=[AnalysisMeasure(field='event_count', semantic_type='count', description='Recorded events', additivity='additive')], visualisation_goal='Show the daily pattern for both cohorts.', query=QueryDefinition(sql='SELECT event_day, cohort, event_count FROM main.fact_events'), observation_rule=None)
    result = AcceptedAnalysisResult(result_id='result_00', relation='analysis."result_00"', row_count=730, columns={'event_day': 'DATE', 'cohort': 'VARCHAR', 'event_count': 'INTEGER'}, profile=[ResultColumnProfile(column_name='event_count', column_type='INTEGER', count=730)])
    captured = {}

    def fake_invoke(prompt, schema, stage, emit, system_prompt, tools=None, **kwargs):
        captured['blocks'] = prompt
        captured['payload'] = {key: value for block in prompt for key, value in json.loads(block['text']).items()}
        captured['schema'] = schema
        captured['limits'] = kwargs['limits']
        return PlottingPlan(function='line', columns={'x': 'event_day', 'y': 'event_count'}, options={})
    monkeypatch.setattr(agents, 'invoke', fake_invoke)
    request = 'Show the daily pattern for both cohorts as a multiple-line chart.'
    agents.plot(spec, result, lambda *args: None,
                tmp_path / 'modellm.duckdb', original_request=request,
                frame=pd.DataFrame({'event_day': ['2026-01-01'], 'cohort': ['A'], 'event_count': [1]}))
    payload = captured['payload']
    assert payload['original_request'] == request
    assert payload['visualisation_goal'] == spec.visualisation_goal
    assert 'concept_id' not in payload
    assert 'variant_field' not in payload
    assert 'finding' not in payload
    assert 'evidence' not in payload
    with pytest.raises(ValidationError, match='missing accepted-result column'):
        captured['schema'].model_validate({'function': 'line', 'columns': {'x': 'event_day', 'y': 'event_count', 'color': 'variable'}, 'options': {}})
    assert 'sample_rows' not in json.dumps(payload)
    assert 'main.fact_events' not in json.dumps(payload)
    assert payload['available_plots'] == plot_descriptions()
    assert payload['available_plot_arguments'] == plot_capabilities()
    assert payload['renderer_templates'] == registered_plot_templates()
    assert 'existing correction path' not in agents.PLOTTING
    result_context = payload['analytical_result']
    assert result_context['population_definition'] == spec.population_definition
    assert result_context['observation_rule'] == spec.observation_rule
    assert result_context['rationale'] == spec.rationale
    assert result_context['variant_field'] == spec.variant_field
    assert result_context['profile_scope'] == 'Full accepted result; rendering applies presentation_selection'
    assert payload['presentation_selection'] == []
    assert 'profile' in result_context
    assert 'dimensions' in result_context
    assert 'measures' in result_context
    assert 'grain' in result_context
    assert captured['limits'] == {'turns': 7}
    shared = captured['blocks'][0]
    agents.plot(spec.model_copy(update={'title': 'Another chart', 'question': 'Another question'}),
                result, lambda *args: None, tmp_path / 'modellm.duckdb', original_request='Another request',
                frame=pd.DataFrame({'event_day': ['2026-01-02'], 'cohort': ['B'], 'event_count': [2]}))
    assert captured['blocks'][0] == shared
    assert set(json.loads(shared['text'])) == {'available_plots', 'available_plot_arguments', 'renderer_templates'}


def test_plot_prompt_carries_row_key_and_field_roles(monkeypatch, tmp_path):
    spec = AnalysisSpec(title='Events', concept_id='events', population_definition='Recorded events', question='How do events vary by cohort?', rationale='Count events.', row_key=['cohort'], grain='one row per cohort', dimensions=[AnalysisDimension(field='cohort', semantic_type='categorical', description='Cohort', role='essential')], measures=[AnalysisMeasure(field='event_count', semantic_type='count', description='Recorded events', additivity='additive', role='supporting')], visualisation_goal='Compare cohorts.', query=QueryDefinition(sql='SELECT cohort, event_count FROM main.fact_events'), observation_rule=None)
    result = AcceptedAnalysisResult(result_id='result_00', relation='analysis."result_00"', row_count=2, columns={'cohort': 'VARCHAR', 'event_count': 'INTEGER'}, profile=[])
    captured = {}

    def fake_invoke(prompt, schema, stage, emit, system_prompt, tools=None, **kwargs):
        captured['payload'] = {key: value for block in prompt for key, value in json.loads(block['text']).items()}
        return PlottingPlan(function='bar', columns={'x': 'cohort', 'y': 'event_count'}, options={})
    monkeypatch.setattr(agents, 'invoke', fake_invoke)
    agents.plot(spec, result, lambda *args: None, tmp_path / 'modellm.duckdb', original_request='Compare cohorts.',
                frame=pd.DataFrame({'cohort': ['A'], 'event_count': [1]}))
    context = captured['payload']['analytical_result']
    assert context['row_key'] == ['cohort']
    assert context['dimensions'][0]['role'] == 'essential'
    assert context['measures'][0]['role'] == 'supporting'


def test_plan_without_row_key_or_role_still_validates():
    analysis = {'title': 'T', 'question': 'Q', 'query': {'sql': 'SELECT a FROM main.t'}, 'concept_id': 'c', 'population_definition': 'P', 'observation_rule': None, 'rationale': 'R', 'grain': 'one row per a', 'dimensions': [{'field': 'a', 'semantic_type': 'categorical', 'description': 'A'}], 'measures': [{'field': 'n', 'semantic_type': 'count', 'description': 'N', 'additivity': 'additive'}], 'visualisation_goal': 'G'}
    qualification = {'qualification_id': 'q1', 'sql': 'SELECT a FROM main.t', 'grain': 'one row per a', 'population_definition': 'P'}
    plan = AnalyticalPlan.model_validate({'analyses': [analysis], 'qualifications': [qualification], 'warnings': []})
    assert plan.analyses[0].row_key is None and plan.qualifications[0].row_key is None
    explicit = AnalyticalPlan.model_validate({'analyses': [{**analysis, 'row_key': None}], 'qualifications': [{**qualification, 'row_key': None}], 'warnings': []})
    assert explicit.analyses[0].row_key is None and explicit.qualifications[0].row_key is None
    assert plan.analyses[0].dimensions[0].role is None and plan.analyses[0].measures[0].role is None


def test_choropleth_map_is_not_offered_and_is_refused_if_named():
    for offered in (plot_capabilities(), plot_descriptions()):
        assert 'choropleth_map' not in offered
        assert 'choropleth' in offered
    result = AcceptedAnalysisResult(result_id='result_00', relation='analysis."result_00"', row_count=1, columns={'region': 'VARCHAR'}, profile=[])
    frame = pd.DataFrame({'region': ['AUS']})
    plan = {'function': 'choropleth_map', 'columns': {'locations': 'region'}, 'options': {}}
    with pytest.raises(ValidationError, match='Unsupported Plotly function: choropleth_map'):
        accepted_result_plot_schema(result, frame=frame).model_validate(plan)
    facts, drawable = describe_plot_rows(frame, 'choropleth_map', {'locations': 'region'})
    assert not drawable
    assert 'Unsupported Plotly function: choropleth_map' in facts


def test_plotter_output_format_says_hover_data_is_a_list():
    result = AcceptedAnalysisResult(result_id='result_00', relation='analysis."result_00"', row_count=1, columns={'a': 'INTEGER'}, profile=[])
    sent = StructuredOutputTool(accepted_result_plot_schema(result, frame=pd.DataFrame({'a': [1]}))).tool_spec
    description = sent['inputSchema']['json']['properties']['columns']['description']
    assert 'hover_data takes a list of field names, not an object.' in description
