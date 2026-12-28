"""The only workflow path accepts uploaded data and agent decisions."""
from pathlib import Path
from types import SimpleNamespace

import pytest
from src import agents
from src.config import ReleaseSettings
from src.core.contracts import AnalysisDimension, AnalysisMeasure, AnalyticalPlan, AnalysisSpec, ConceptualPlan, BusinessProcessPlan, DbtFile, DimensionalPlan, DimensionPlan, FactDimensionLink, FactPlan, PlottingPlan, SourceMatchPath, ModelOutput, FieldDefinition, FieldRef, MatchStep, MatchPair, OutputKeyPair, QueryDefinition
from src.workflow import run
import src.workflow as workflow_module

@pytest.fixture
def workflow_case(tmp_path: Path, monkeypatch):
    accounts = tmp_path / 'accounts.csv'
    events = tmp_path / 'events.csv'
    accounts.write_text('account_id,account_name\n1,North\n2,South\n')
    events.write_text('event_id,account_id,event_date,amount\n10,1,2026-01-01,12\n11,1,2026-01-02,8\n12,2,2026-01-02,5\n')
    plan = ConceptualPlan(assumptions=[], unresolved_questions=[], business_processes=[BusinessProcessPlan(name='event_recording', description='Record each event')], dimensions=[DimensionPlan(name='dim_account', business_entity='Account', grain='one row per account', source_datasets=['accounts'], natural_key_fields=['account_key'], surrogate_key='account_key', output_fields=[ModelOutput(name='account_key', description='Account ID', definition=FieldDefinition(kind='copy', inputs=[FieldRef(dataset='accounts', column='account_id')])), ModelOutput(name='account_name', description='Account name', definition=FieldDefinition(kind='copy', inputs=[FieldRef(dataset='accounts', column='account_name')]))], grain_key_fields=['account_key'])], facts=[FactPlan(name='fact_events', business_process='event_recording', fact_type='transaction', grain='one row per event', dimension_links=[FactDimensionLink(dimension_model='dim_account', source_paths=[SourceMatchPath(source_dataset='events', steps=[MatchStep(pairs=[MatchPair(left=FieldRef(column='account_id', dataset='events'), right=FieldRef(column='account_key', model='dim_account'))])])], unmatched_policy='exclude', key_pairs=[OutputKeyPair(fact_field='account_key', dimension_field='account_key')])], output_fields=[ModelOutput(name='event_id', description='Event ID', definition=FieldDefinition(kind='copy', inputs=[FieldRef(dataset='events', column='event_id')])), ModelOutput(name='account_key', description='Account match', definition=FieldDefinition(kind='copy', inputs=[FieldRef(dataset='events', column='account_id')])), ModelOutput(name='event_date', description='Event date', definition=FieldDefinition(kind='copy', inputs=[FieldRef(dataset='events', column='event_date')])), ModelOutput(name='amount', description='Event amount', additivity='additive', definition=FieldDefinition(kind='copy', inputs=[FieldRef(dataset='events', column='amount')]))], grain_key_fields=['event_id'], modelling_rationale='Reusable recorded observations at the declared grain')])
    implementation = DimensionalPlan(files=[DbtFile(path='dim_account.sql', content="SELECT account_id AS account_key, account_id, account_name FROM {{ source('raw', 'accounts') }}"), DbtFile(path='fact_events.sql', content="SELECT event_id, account_id AS account_key, event_date, amount FROM {{ source('raw', 'events') }}"), DbtFile(path='schema.yml', content="version: 2\nmodels:\n  - name: dim_account\n    columns:\n      - name: account_key\n        data_tests: [unique, not_null]\n  - name: fact_events\n    columns:\n      - name: event_id\n        data_tests: [unique, not_null]\n      - name: account_key\n        data_tests:\n          - not_null\n          - relationships:\n              arguments:\n                to: ref('dim_account')\n                field: account_key\n")], explanation='Event grain with shared account context')
    analysis = AnalyticalPlan(analyses=[AnalysisSpec(title='Amount by account', concept_id='amount_by_account', population_definition='Recorded events with matching accounts', question='Which accounts have the largest recorded amount?', rationale='Sum atomic event amounts using the validated account relationship.', grain='one row per account', dimensions=[AnalysisDimension(field='account_name', semantic_type='categorical', description='Account')], measures=[AnalysisMeasure(field='total_amount', semantic_type='numeric', description='Total recorded amount', additivity='additive')], visualisation_goal='Compare account totals', query=QueryDefinition(sql='SELECT d.account_name, SUM(f.amount) AS total_amount FROM main.fact_events f JOIN main.dim_account d USING (account_key) GROUP BY d.account_name ORDER BY total_amount DESC'), observation_rule=None)], qualifications=[], warnings=[])
    monkeypatch.setattr(agents, 'conceptual', lambda *args, **kwargs: plan)
    implementation_failures = []

    def fake_implement(*args, **kwargs):
        implementation_failures.append(kwargs.get('failure', ''))
        if len(implementation_failures) == 1:
            return DimensionalPlan(files=[file for file in implementation.files if file.path != 'fact_events.sql'], explanation='Incomplete first proposal')
        return implementation
    monkeypatch.setattr(agents, 'implement', fake_implement)
    real_run_dbt = workflow_module.run_dbt
    compile_calls = 0

    def sequential_dbt_failures(project, command):
        nonlocal compile_calls
        if command == 'compile':
            compile_calls += 1
            if compile_calls <= 1:
                return {'command': command, 'ok': False, 'output': f'independent dbt error {compile_calls}'}
        return real_run_dbt(project, command)
    monkeypatch.setattr(workflow_module, 'run_dbt', sequential_dbt_failures)
    analysis_calls = []

    def fake_analyse(*args, **kwargs):
        analysis_calls.append(kwargs.get('feedback', ''))
        proposed = analysis.model_copy(deep=True)
        if len(analysis_calls) == 1:
            proposed.analyses[0].query.sql = 'SELECT d.account_name, missing AS total_amount FROM main.dim_account d'
        return proposed
    monkeypatch.setattr(agents, 'analyse', fake_analyse)

    plot_requests = []

    def fake_interpret(*args, **kwargs):
        raise AssertionError('Finding is disabled and must not be invoked')
    monkeypatch.setattr(agents, 'interpret', fake_interpret)

    def fake_plot(*args, original_request, **kwargs):
        plot_requests.append(original_request)
        return PlottingPlan(function='bar', columns={'x': 'account_name', 'y': 'total_amount'}, options={})
    monkeypatch.setattr(agents, 'plot', fake_plot)
    return SimpleNamespace(paths=[accounts, events], root=tmp_path / 'runs',
                           implementation_failures=implementation_failures, analysis_calls=analysis_calls,
                           plot_requests=plot_requests)


def test_uploaded_data_follows_agent_path_through_dbt_and_plot(workflow_case):
    implementation_failures = workflow_case.implementation_failures
    analysis_calls = workflow_case.analysis_calls
    result = run(workflow_case.paths, 'Compare accounts', workflow_case.root)
    assert result['status'] == 'complete', result.get('error')
    assert result['repair_attempts'] == 2
    assert implementation_failures[0] == ''
    assert 'fact_events' in implementation_failures[1]
    assert 'independent dbt error 1' in implementation_failures[2]
    assert len(result['dbt_attempts']) == 3
    assert [item['status'] for item in result['dbt_attempts']] == ['rejected', 'rejected', 'accepted']
    assert all((Path(item['artifact']).exists() for item in result['dbt_attempts']))
    assert len(result['analysis_attempts']) == 2
    assert result['analysis_attempts'][0]['status'] == 'rejected'
    assert 'missing' in analysis_calls[1]
    assert set(result['model_names']) == {'dim_account', 'fact_events'}
    assert result['analysis_results'][0]['rows'] == 2
    assert result['plot_specs'][0]['function'] == 'bar'
    assert result['findings'] == []
    assert result['finding_attempts'] == []
    assert result['evidence'] == []
    assert not any(event['stage'] == 'analytical finding' for event in result['events'])
    assert not any(agent['agent'] == 'Finding' for agent in result['usage']['agents'])
    assert workflow_case.plot_requests == ['Compare accounts']
    assert [item['kind'] for item in result['events']].count('contract_check') >= 4
    assert result['events'][-1]['message'] == 'Validated dashboard is ready'
    assert (Path(result['run_dir']) / result['charts'][0]['file']).exists()


def analyses_sent(monkeypatch, *counts):
    """Each Analyst call returns the next count of valid analyses, repeating the last; returns the feedback seen."""
    agents.analyse()  # the fixture's first proposal has broken SQL
    valid = agents.analyse()
    spec = valid.analyses[0]
    feedback = []

    def analyse(*args, **kwargs):
        count = counts[min(len(feedback), len(counts) - 1)]
        feedback.append(kwargs['feedback'])
        return valid.model_copy(update={'analyses': [
            spec.model_copy(update={'title': f'{spec.title} {number}'}) for number in range(count)]})
    monkeypatch.setattr(agents, 'analyse', analyse)
    return feedback


TOO_MANY = 'Analysis plan (analysis count) failed: 2 analyses were returned; the limit is 1'


def test_too_many_analyses_go_back_to_the_analyst(workflow_case, monkeypatch):
    feedback = analyses_sent(monkeypatch, 2, 1)
    result = run(workflow_case.paths, 'Compare accounts', workflow_case.root,
                 settings=ReleaseSettings(max_analyses=1))
    assert result['status'] == 'complete', result.get('error')
    assert feedback == ['', TOO_MANY]
    assert [(a['status'], a.get('index')) for a in result['analysis_attempts']] == [('rejected', -1), ('accepted', None)]
    assert [e['detail'] for e in result['events']
            if (e['stage'], e['kind']) == ('analytical interpretation', 'repair')] == [{'error': TOO_MANY}]
    assert len(result['analysis']['analyses']) == len(result['analysis_results']) == 1


def test_too_many_analyses_every_time_fails_the_run(workflow_case, monkeypatch):
    feedback = analyses_sent(monkeypatch, 2)
    result = run(workflow_case.paths, 'Compare accounts', workflow_case.root,
                 settings=ReleaseSettings(max_analyses=1))
    assert result['status'] == 'failed'
    assert result['error'] == f'AnalysisAcceptanceError: {TOO_MANY}'
    assert feedback == ['', TOO_MANY, TOO_MANY]
    assert [a['status'] for a in result['analysis_attempts']] == ['rejected'] * 3
    assert 'analysis' not in result and 'analysis_results' not in result


def test_a_skipped_chart_changes_the_final_message(workflow_case, monkeypatch):
    analyses_sent(monkeypatch, 2)
    plot = agents.plot

    def fail_second(spec, *args, **kwargs):
        if spec.title.endswith('1'):
            raise ValueError('unusable plot')
        return plot(spec, *args, **kwargs)
    monkeypatch.setattr(agents, 'plot', fail_second)
    result = run(workflow_case.paths, 'Compare accounts', workflow_case.root)
    assert result['status'] == 'complete', result.get('error')
    assert result['events'][-1]['message'] == 'Dashboard is ready, but 1 of 2 charts is missing'


def test_tracker_failure_preserves_terminal_record(workflow_case, monkeypatch):
    calls = []
    def reject_ledger(*args):
        calls.append("tracker")
        raise OSError("Ledger unavailable")
    monkeypatch.setattr(workflow_module, "record_run", reject_ledger)
    events = []
    state = run(workflow_case.paths, "Compare accounts", workflow_case.root, on_event=events.append)
    assert state["status"] == "complete"
    terminal = [event for event in state["events"] if event["stage"] == "dashboard completion"]
    assert len(terminal) == 1 and terminal[0]["kind"] == "done"
    assert calls == ["tracker", "tracker"]
    assert state["experiment_tracker_error"] == "OSError: Ledger unavailable"
    assert not any(event["stage"] == "experiment tracking" for event in events)
    import json
    assert json.loads((Path(state["run_dir"]) / "result.json").read_text()) == state
    assert not (Path(state["run_dir"]) / "input").exists()


def test_plan_summary_is_persisted_inside_plan(workflow_case, monkeypatch):
    base = agents.conceptual()
    plan = type(base).model_validate({**base.model_dump(), 'summary': {
        'question': 'How do accounts compare?', 'observations': [], 'assumptions': [], 'open_questions': [],
        'fact_notes': [{'fact': 'fact_events', 'headline': 'One row per event'}]}})
    monkeypatch.setattr(agents, 'conceptual', lambda *args, **kwargs: plan)
    result = run(workflow_case.paths, 'Compare accounts', workflow_case.root)
    assert result['status'] == 'complete', result.get('error')
    assert result['plan']['summary']['fact_notes'][0]['fact'] == 'fact_events'
