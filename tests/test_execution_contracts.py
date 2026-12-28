"""Run-scoped contracts use discovered fields rather than a fixed business schema."""
import json
from copy import deepcopy
from pathlib import Path
from types import SimpleNamespace
import duckdb
import pytest
from pydantic import ValidationError
from strands.tools.structured_output.structured_output_tool import StructuredOutputTool
from local_model import LocalModel
from test_static_demo import export_record, record
from src import agents
from src.data import profile, relationships
from src.ui.story import agent_log
from src.analysis import (
    AnalysisAcceptanceError, accept_analyses, analysis_statement,
)
from src.core.prompt.analysis import ANALYSIS
from src.core.prompt.conceptual import CONCEPTUAL_MODEL, CONCEPTUAL_REFERENCE_GUIDANCE
from src.modelling_validation import (
    validate_built_models,
)
from src.core.contracts import AnalysisDimension, AnalysisMeasure, AnalyticalPlan, AnalysisSpec, ConceptualPlan, BusinessProcessPlan, DimensionPlan, FactDimensionLink, FactPlan, RatioComponents, SharedQualification, SourceMatchPath, ModelOutput, FieldDefinition, FieldRef, MatchStep, MatchPair, OutputKeyPair, QueryDefinition, upgrade_record
from src.modelling_validation import (
    fact_sources, plan_issues,
)

def source_plan() -> ConceptualPlan:
    """Use names that have no relationship to the recorded customer fixture."""
    return ConceptualPlan(assumptions=[], unresolved_questions=[], business_processes=[BusinessProcessPlan(name='observation', description='Specimens were observed')], dimensions=[DimensionPlan(name='dim_specimen', business_entity='Specimen', grain='one row per specimen', source_datasets=['registry'], natural_key_fields=['specimen id'], surrogate_key='specimen id', output_fields=[ModelOutput(name='specimen id', description='Registry identifier', definition=FieldDefinition(kind='copy', inputs=[FieldRef(dataset='registry', column='Specimen Code')])), ModelOutput(name='field code', description='Field match code', definition=FieldDefinition(kind='copy', inputs=[FieldRef(dataset='registry', column='Field Ref')])), ModelOutput(name='lab code', description='Lab match code', definition=FieldDefinition(kind='copy', inputs=[FieldRef(dataset='registry', column='Lab Ref')]))], grain_key_fields=['specimen id'])], facts=[FactPlan(name='fact_observations', business_process='observation', fact_type='transaction', grain='one row per observation', dimension_links=[FactDimensionLink(dimension_model='dim_specimen', source_paths=[SourceMatchPath(source_dataset='field_notes', steps=[MatchStep(pairs=[MatchPair(left=FieldRef(column='Field Ref', dataset='field_notes'), right=FieldRef(column='field code', model='dim_specimen'))])]), SourceMatchPath(source_dataset='lab_notes', steps=[MatchStep(pairs=[MatchPair(left=FieldRef(column='Lab Ref', dataset='lab_notes'), right=FieldRef(column='lab code', model='dim_specimen'))])])], unmatched_policy='null', key_pairs=[OutputKeyPair(fact_field='specimen link', dimension_field='specimen id')])], output_fields=[ModelOutput(name='observation id', description='Observation identity', definition=FieldDefinition(kind='generate', inputs=[], explanation='Generated from source observation identity')), ModelOutput(name='specimen link', description='Specimen reference', definition=FieldDefinition(kind='generate', inputs=[], explanation='Matched through declared source paths')), ModelOutput(name='observation count', description='One observation', additivity='additive', definition=FieldDefinition(kind='constant', inputs=[], explanation='constant 1', value=1))], grain_key_fields=['observation id'], modelling_rationale='Reusable recorded observations at the declared grain')])

def profiles() -> dict:
    return {'registry': {'columns': [{'name': name} for name in ('Specimen Code', 'Field Ref', 'Lab Ref')]}, 'field_notes': {'columns': [{'name': 'Field Ref'}]}, 'lab_notes': {'columns': [{'name': 'Lab Ref'}]}}

def analysis_spec(sql: str, *, components: RatioComponents | None=None) -> AnalysisSpec:
    measures = [AnalysisMeasure(field='observed', semantic_type='count', description='Observed count', additivity='additive', components=components)]
    return AnalysisSpec(title='Observation result', question='How many observations?', concept_id='observations', population_definition='Observed specimens', rationale='Count the accepted observations', grain='one row per specimen', dimensions=[AnalysisDimension(field='specimen', semantic_type='categorical', description='Specimen')], measures=measures, visualisation_goal='Show observations by specimen', query=QueryDefinition(sql=sql), observation_rule=None)

def test_source_references_are_exact_and_support_multiple_paths():
    plan = source_plan()
    assert plan_issues(plan, profiles()) == []
    changed = source_plan()
    changed.dimensions[0].output_fields[1].definition.inputs[0].column = 'field_ref'
    issues = plan_issues(changed, profiles())
    assert any(('registry.field_ref' in issue.message and 'Field Ref' in issue.expected for issue in issues))
    plan.business_processes.append(BusinessProcessPlan(name='unimplemented', description='No supporting fact'))
    assert {issue.code for issue in plan_issues(plan, profiles())} == {'unimplemented_process'}


# Plans rejected in December 2026 only for listing planned dim_ tables as a fact's files.
REJECTED_PLANS = json.loads((Path(__file__).parent / 'fixtures' / 'contract_7_rejected_plans.json').read_text())


@pytest.mark.parametrize('run', REJECTED_PLANS)
def test_recorded_rejected_plans_pass_after_conversion(run):
    record, source_profiles = REJECTED_PLANS[run]['plan'], REJECTED_PLANS[run]['profiles']
    original = deepcopy(record)
    converted = upgrade_record(record)
    assert record == original
    assert upgrade_record(converted) == converted
    assert plan_issues(ConceptualPlan.model_validate(converted), source_profiles) == []


def test_a_fact_may_not_list_source_files():
    record = source_plan().model_dump()
    record['facts'][0]['source_datasets'] = ['field_notes']
    with pytest.raises(ValidationError, match='source_datasets'):
        ConceptualPlan.model_validate(record)


def test_path_from_an_unknown_file_is_rejected_and_uploaded_files_are_listed():
    plan = source_plan()
    plan.facts[0].dimension_links[0].source_paths[0].source_dataset = 'dim_specimen'
    issues = [issue for issue in plan_issues(plan, profiles()) if issue.path.endswith('source_paths[0]')]
    assert [issue.code for issue in issues] == ['unknown_source']
    assert issues[0].expected == ['field_notes', 'lab_notes', 'registry']
    assert 'field_notes, lab_notes, registry' in issues[0].message


def first_match(plan):
    return plan.facts[0].dimension_links[0].source_paths[0].steps[0].pairs[0]


def start_from_an_unreached_file(plan):
    first_match(plan).left = FieldRef(dataset='lab_notes', column='Lab Ref')


def end_at_a_file(plan):
    first_match(plan).right = FieldRef(dataset='registry', column='Field Ref')


def copy_from_an_unknown_file(plan):
    plan.facts[0].output_fields[0].definition = FieldDefinition(kind='copy', inputs=[
        FieldRef(dataset='readings', column='Reading')])


def use_an_unlisted_file(plan):
    plan.dimensions[0].output_fields[1].definition.inputs = [
        FieldRef(dataset='field_notes', column='Field Ref')]


def list_a_planned_table(plan):
    plan.dimensions[0].source_datasets.append('fact_observations')


@pytest.mark.parametrize('change, code', [
    (start_from_an_unreached_file, 'disconnected_path'),
    (end_at_a_file, 'wrong_path_destination'),
    (copy_from_an_unknown_file, 'unknown_source'),
    (use_an_unlisted_file, 'undeclared_source'),
    (list_a_planned_table, 'unknown_source'),
])
def test_plan_check_rejects(change, code):
    plan = source_plan()
    change(plan)
    assert [issue.code for issue in plan_issues(plan, profiles())] == [code]


@pytest.mark.parametrize('names', [
    {'dataset': 'registry', 'model': 'dim_specimen'}, {}, {'dataset': ''}, {'model': ''},
    {'dataset': 'registry', 'model': ''},
])
def test_a_reference_names_exactly_one_of_dataset_or_model(names):
    with pytest.raises(ValidationError, match='give exactly one'):
        FieldRef(column='Field Ref', **names)


# What contract 7 built for the queries below: a direct one and a shared-population one.
RECORDED_SQL = [
    'SELECT specimen FROM main.fact_observations',
    'WITH __modellm_population AS (SELECT specimen FROM main.fact_observations) SELECT * FROM '
    '(SELECT specimen, COUNT(*) AS observed FROM __modellm_population GROUP BY specimen) AS accepted_variant',
]


def two_query_analysis() -> AnalyticalPlan:
    direct = analysis_spec('SELECT specimen FROM main.fact_observations')
    shared = analysis_spec('SELECT specimen FROM main.fact_observations')
    shared.query = QueryDefinition(qualification_id='observations',
                                   sql='SELECT specimen, COUNT(*) AS observed FROM __modellm_population GROUP BY specimen')
    qualification = SharedQualification(qualification_id='observations', sql='SELECT specimen FROM main.fact_observations',
                                        grain='one row per observation', population_definition='Observed specimens')
    return AnalyticalPlan(analyses=[direct, shared], qualifications=[qualification], warnings=[])


def statements(plan: AnalyticalPlan) -> list[str]:
    return [analysis_statement(spec, plan, ['fact_observations']) for spec in plan.analyses]


def test_direct_and_shared_population_queries_run_the_same_sql():
    assert statements(two_query_analysis()) == RECORDED_SQL
    with pytest.raises(ValidationError, match='qualification_id'):
        QueryDefinition(sql='SELECT 1', qualification_id='')
    with pytest.raises(ValidationError, match='needs the qualification_id'):
        QueryDefinition(sql='SELECT specimen FROM __modellm_population')


def test_a_recorded_analysis_converts_and_gives_identical_sql():
    record = two_query_analysis().model_dump()
    record['analyses'][0]['query']['kind'] = 'direct'
    record['analyses'][1]['query']['kind'] = 'qualified'
    original = deepcopy(record)
    with pytest.raises(ValidationError, match='kind'):
        AnalyticalPlan.model_validate(record)
    converted = upgrade_record(record)
    assert record == original
    assert upgrade_record(converted) == converted
    assert statements(AnalyticalPlan.model_validate(converted)) == RECORDED_SQL
    # A kind that contradicts its names is not hidden.
    for index, kind in enumerate(['qualified', 'direct']):
        wrong = deepcopy(original)
        wrong['analyses'][index]['query']['kind'] = kind
        with pytest.raises(ValidationError, match='kind'):
            AnalyticalPlan.model_validate(upgrade_record(wrong))
    wrong = source_plan().model_dump()
    wrong['dimensions'][0]['output_fields'][0]['definition']['inputs'][0]['kind'] = 'model'
    with pytest.raises(ValidationError, match='kind'):
        ConceptualPlan.model_validate(upgrade_record(wrong))


def test_prompts_and_formats_do_not_mention_the_removed_fields():
    assert 'kind' not in FieldRef.model_json_schema()['properties']
    assert 'kind' not in QueryDefinition.model_json_schema()['properties']
    for removed in ('kind', '`direct`', '`qualified`', 'qualified analysis'):
        assert removed not in ANALYSIS
    assert 'kind=' not in CONCEPTUAL_REFERENCE_GUIDANCE
    assert 'Input references use `column`' in CONCEPTUAL_MODEL
    # FieldDefinition.kind stays, and is the only kind the Modeller is told about.
    assert CONCEPTUAL_MODEL.count('`kind`') == 1
    assert 'Each definition uses `kind`' in CONCEPTUAL_MODEL


def test_fact_files_come_from_inputs_paths_and_linked_dimensions():
    plan = source_plan()
    fact = plan.facts[0]
    # A calendar range file is named only by the dimension; a field input only by the fact.
    plan.dimensions[0].source_datasets.append('date_range')
    fact.output_fields[0].definition = FieldDefinition(kind='derive', explanation='Kept identity', inputs=[
        FieldRef(dataset='readings', column='Reading')])
    # Files named only by a path: its start, and an endpoint of one of its steps.
    path = fact.dimension_links[0].source_paths[0]
    path.source_dataset = 'path_start'
    path.steps[0].pairs[0].left.dataset = 'path_step'
    assert fact_sources(plan, fact) == ['date_range', 'lab_notes', 'path_start', 'path_step', 'readings', 'registry']
    fact.dimension_links[0].dimension_model = 'dim_missing'
    # An unknown dimension is the plan check's to report; registry came only through that link.
    assert fact_sources(plan, fact) == ['lab_notes', 'path_start', 'path_step', 'readings']


def test_built_outputs_and_declared_grain_are_checked(tmp_path: Path):
    database = tmp_path / 'models.duckdb'
    with duckdb.connect(str(database)) as con:
        con.execute('CREATE TABLE main.dim_specimen AS SELECT 1 AS "specimen id", 7 AS "field code"')
        con.execute('CREATE TABLE main.fact_observations AS SELECT 1 AS "observation id", 1 AS "specimen link", 1 AS "observation count" UNION ALL SELECT 1, 1, 1')
    built = {'dim_specimen': {'specimen id': 'INTEGER', 'field code': 'INTEGER'}, 'fact_observations': {'observation id': 'INTEGER', 'specimen link': 'INTEGER', 'observation count': 'INTEGER'}}
    issues = validate_built_models(database, source_plan(), built)
    assert any(('lab code' in issue for issue in issues))
    assert any(('duplicates declared grain keys' in issue for issue in issues))

def test_analysis_acceptance_rolls_back_all_results_and_retries_cleanly(tmp_path: Path):
    database = tmp_path / 'modellm.duckdb'
    with duckdb.connect(str(database)) as con:
        con.execute("CREATE TABLE main.fact_observations AS SELECT 'fern' AS specimen, 2 AS observed")
    good = 'SELECT specimen, observed FROM main.fact_observations'
    bad = 'SELECT specimen, missing AS observed FROM main.fact_observations'
    with pytest.raises(AnalysisAcceptanceError, match='missing'):
        accept_analyses(database, ['fact_observations'], AnalyticalPlan(analyses=[analysis_spec(good), analysis_spec(bad)], qualifications=[], warnings=[]))
    with duckdb.connect(str(database), read_only=True) as con:
        tables = con.execute("SELECT table_name FROM information_schema.tables WHERE table_schema = 'analysis'").fetchall()
    assert tables == []
    accepted = accept_analyses(database, ['fact_observations'], AnalyticalPlan(analyses=[analysis_spec(good)], qualifications=[], warnings=[]))
    assert accepted[0][1].row_count == 1

def test_shared_qualification_variants_cannot_read_other_sources(tmp_path: Path):
    database = tmp_path / 'variants.duckdb'
    with duckdb.connect(str(database)) as con:
        con.execute("CREATE TABLE main.fact_observations AS SELECT 'fern' AS specimen, 2 AS observed")
        con.execute('CREATE SCHEMA raw')
        con.execute('CREATE TABLE raw.secret AS SELECT 99 AS observed')
    qualification = SharedQualification(qualification_id='observations', sql='SELECT specimen, observed FROM main.fact_observations', grain='one row per observation', population_definition='Observed specimens')
    spec = analysis_spec('SELECT specimen, observed FROM main.fact_observations')
    spec.query = QueryDefinition(qualification_id='observations', sql='SELECT specimen, SUM(observed) AS observed FROM __modellm_population GROUP BY specimen')
    accepted = accept_analyses(database, ['fact_observations'], AnalyticalPlan(qualifications=[qualification], analyses=[spec], warnings=[]))
    assert accepted[0][1].row_count == 1
    spec.query.sql = 'SELECT p.specimen, s.observed FROM __modellm_population p JOIN raw.secret s ON true'
    with pytest.raises(AnalysisAcceptanceError, match='another table|shared population'):
        accept_analyses(database, ['fact_observations'], AnalyticalPlan(qualifications=[qualification], analyses=[spec], warnings=[]))

def test_ratio_components_must_exist_in_accepted_result(tmp_path: Path):
    database = tmp_path / 'ratio.duckdb'
    with duckdb.connect(str(database)) as con:
        con.execute("CREATE TABLE main.fact_observations AS SELECT 'fern' AS specimen, 2 AS observed")
    spec = analysis_spec('SELECT specimen, observed FROM main.fact_observations', components=RatioComponents(numerator_field='observed', denominator_field='possible'))
    with pytest.raises(AnalysisAcceptanceError, match='possible'):
        accept_analyses(database, ['fact_observations'], AnalyticalPlan(analyses=[spec], qualifications=[], warnings=[]))

def test_empty_results_preserve_current_result_schema(tmp_path: Path):
    database = tmp_path / 'empty.duckdb'
    with duckdb.connect(str(database)) as con:
        con.execute("CREATE TABLE main.fact_observations AS SELECT 'fern' AS specimen, 2 AS observed")
    spec = analysis_spec("SELECT specimen, observed FROM main.fact_observations WHERE specimen = 'moss'")
    # Current contracts accept empty results; plotting renders a figure without a new model call.
    accepted = accept_analyses(database, ['fact_observations'], AnalyticalPlan(analyses=[spec], qualifications=[], warnings=[]))
    assert accepted[0][1].row_count == 0
    assert set(accepted[0][1].columns) == {'specimen', 'observed'}


def test_variant_expansion_is_checked_before_analysis_commit(tmp_path: Path):
    database = tmp_path / 'variants_limit.duckdb'
    with duckdb.connect(str(database)) as con:
        con.execute("CREATE TABLE main.fact_observations AS SELECT * FROM (VALUES "
                    "('fern', 2), ('moss', 3), ('fern', 4)) t(specimen, observed)")
    spec = analysis_spec('SELECT specimen, observed FROM main.fact_observations')
    spec.variant_field = 'observed'
    plan = AnalyticalPlan(analyses=[spec], qualifications=[], warnings=[])
    with pytest.raises(AnalysisAcceptanceError, match='3 figures.*limit of 2'):
        accept_analyses(database, ['fact_observations'], plan, max_charts=2)
    with duckdb.connect(str(database), read_only=True) as con:
        assert not con.execute("SELECT 1 FROM information_schema.tables "
                               "WHERE table_schema = 'analysis'").fetchall()
    spec.variant_field = 'specimen'
    assert len(accept_analyses(database, ['fact_observations'], plan, max_charts=2)) == 1


def plan_summary() -> dict:
    card = {'headline': 'Specimens are matched by two codes', 'detail': 'Field and lab notes use different codes.'}
    return {'question': 'How are specimens observed?', 'observations': [card], 'assumptions': [card], 'open_questions': [],
            'fact_notes': [{'fact': 'fact_observations', 'headline': 'One row per observation'}]}


def test_plan_summary_is_optional_and_closed():
    plan = source_plan()
    legacy = plan.model_dump(exclude={'summary'})
    assert ConceptualPlan.model_validate(legacy).summary is None
    with_summary = ConceptualPlan.model_validate({**legacy, 'summary': plan_summary()})
    assert with_summary.summary.fact_notes[0].fact == 'fact_observations'
    bad = plan_summary()
    bad['observations'][0]['extra'] = 'x'
    with pytest.raises(Exception):
        ConceptualPlan.model_validate({**legacy, 'summary': bad})


def test_summary_is_excluded_from_dbt_and_analysis_payloads(tmp_path: Path, monkeypatch):
    from src import agents
    plain = source_plan()
    summarised = ConceptualPlan.model_validate({**plain.model_dump(exclude={'summary'}), 'summary': plan_summary()})
    database = tmp_path / 'modellm.duckdb'
    duckdb.connect(str(database)).close()
    prompts = []

    def fake_invoke(prompt, schema, *args, **kwargs):
        prompts.append(prompt)
        raise RuntimeError('stop')
    monkeypatch.setattr(agents, 'invoke', fake_invoke)
    for plan in (plain, summarised):
        with pytest.raises(RuntimeError):
            agents.implement(plan, {}, [], lambda *a: None)
        with pytest.raises(RuntimeError):
            agents.analyse('request', plan, {}, {}, lambda *a: None, database)
    assert all('summary' not in prompt for prompt in prompts)
    assert prompts[0] == prompts[2] and prompts[1] == prompts[3]


def model_the_cards(monkeypatch, *summaries):
    """Run the Modeller through the SDK, submitting one plan per summary."""
    import strands.models
    plan = source_plan().model_dump(exclude={'summary'})
    models, events = [], []

    class FakeBedrockModel(LocalModel):
        def __init__(self, **kwargs):
            super().__init__([('ConceptualPlan', {**plan, 'summary': summary}) for summary in summaries])
            self.client = SimpleNamespace(meta=SimpleNamespace(region_name=kwargs['region_name']))
            models.append(self)

    monkeypatch.setattr(strands.models, 'BedrockModel', FakeBedrockModel)

    def emit(stage, kind, message, detail=None):
        events.append({'time': '2026-11-10T02:05:11+00:00', 'stage': stage, 'kind': kind,
                       'message': message, 'detail': detail})

    result = agents.conceptual('How are specimens observed?', profiles(), [], emit)
    return result, models[0].requests, events


def assert_cards_go_back(monkeypatch, summary):
    result, requests, events = model_the_cards(monkeypatch, summary, plan_summary())
    assert len(requests) == 2
    errors = [block['toolResult']['content'][0]['text'] for message in requests[1]
              for block in message['content'] if 'toolResult' in block]
    # The message the plain contract gives for any summary that isn't an object.
    assert errors == ["Validation failed for ConceptualPlan. Please fix the following errors:\n"
                      "- Field 'summary': Input should be a valid dictionary or instance of PlanSummary"]
    assert not [event for event in events if event['kind'] == 'format_fix']
    assert result.summary.model_dump() == plan_summary()


def test_page_cards_with_a_stray_bracket_are_read_in_one_call_and_recorded(monkeypatch, tmp_path):
    result, requests, events = model_the_cards(monkeypatch, json.dumps(plan_summary()) + ']')
    assert len(requests) == 1
    plain = ConceptualPlan.model_validate({**source_plan().model_dump(), 'summary': plan_summary()})
    assert result.model_dump() == plain.model_dump()
    [fix] = [event for event in events if event['kind'] == 'format_fix']
    assert (fix['stage'], fix['detail']) == ('conceptual modelling', {'removed': ']'})

    others = [event for event in events if event is not fix]
    log = agent_log(events, ('conceptual modelling',))
    assert log and log == agent_log(others, ('conceptual modelling',))
    pages = []
    for name, run_events in (('with', events), ('without', others)):
        (tmp_path / name).mkdir()
        out = export_record(tmp_path / name, events=record()['events'] + run_events)
        pages.append((out / 'index.html').read_text())
    assert pages[0] == pages[1] and fix['message'] not in pages[0]


def test_page_cards_cut_short_go_back(monkeypatch):
    assert_cards_go_back(monkeypatch, json.dumps(plan_summary())[:-20])


def test_page_cards_followed_by_words_go_back(monkeypatch):
    assert_cards_go_back(monkeypatch, json.dumps(plan_summary()) + '] Those are the cards.')


@pytest.mark.parametrize('summary', [
    json.dumps(plan_summary()),
    ' ' + json.dumps(plan_summary()) + ' \n',
    json.dumps(plan_summary()) + json.dumps(plan_summary()) + ']',
    json.dumps([plan_summary()]) + ']',
    '7]',
    7,
    [plan_summary()],
    json.dumps({**plan_summary(), 'extra': 'x'}) + ']',
    '{"a":' * 100_000 + ']',
], ids=['nothing stray', 'only white space', 'second object', 'list as text', 'number as text', 'number',
        'list', 'stray bracket but broken format', 'nested too deep to read'])
def test_other_broken_page_cards_go_back(monkeypatch, summary):
    assert_cards_go_back(monkeypatch, summary)


def test_the_page_card_check_leaves_the_format_the_model_sees_unchanged(monkeypatch):
    _, _, events = model_the_cards(monkeypatch, plan_summary())
    [sent] = [event['detail']['tool_spec'] for event in events if event['kind'] == 'contract_schema']
    assert sent == StructuredOutputTool(ConceptualPlan).tool_spec


def test_recorded_broken_page_cards_are_read():
    recorded = json.loads((Path(__file__).parent / 'fixtures' / 'broken_page_cards.json').read_text(encoding='utf-8'))
    assert len(recorded) == 3
    plan = source_plan().model_dump(exclude={'summary'})
    for text in recorded.values():
        with pytest.raises(ValidationError):
            ConceptualPlan.model_validate({**plan, 'summary': text})
        events = []
        result = agents.checked_summary_schema(lambda *event: events.append(event)).model_validate(
            {**plan, 'summary': text})
        assert result.summary.model_dump() == json.loads(text[:-1])
        assert [event[3] for event in events] == [{'removed': ']'}]


def source_tables(tmp_path: Path, **tables: str):
    database = tmp_path / 'sources.duckdb'
    with duckdb.connect(database) as con:
        con.execute('CREATE SCHEMA raw')
        for name, query in tables.items():
            con.execute(f'CREATE TABLE raw.{name} AS {query}')
    profiles = profile(database, list(tables))
    return profiles, relationships(database, profiles)


def test_a_key_with_blanks_is_unique_only_among_its_values(tmp_path: Path):
    profiles, _ = source_tables(
        tmp_path,
        parcels="SELECT * FROM (VALUES (1, 'a', 'x', NULL), (2, 'b', 'x', NULL), (3, NULL, 'y', NULL)) t(parcel_id, tag, shelf, note)",
        empty="SELECT 1 AS empty_id WHERE false",
    )
    flags = {c['name']: (c['unique'], c['unique_non_null']) for p in profiles.values() for c in p['columns']}
    assert flags == {'parcel_id': (True, True), 'tag': (False, True), 'shelf': (False, False),
                     'note': (False, False), 'empty_id': (True, False)}


def test_a_column_with_few_values_lists_all_of_them_and_says_so(tmp_path: Path):
    profiles, _ = source_tables(
        tmp_path,
        kilns="SELECT 'K' || (6 - i % 6) AS six, 'g' || (i % 20 + 10) AS twenty, 'h' || (i % 21) AS twenty_one "
              "FROM range(84) t(i)",
    )
    columns = {c['name']: c for c in profiles['kilns']['columns']}
    six = ['K1', 'K2', 'K3', 'K4', 'K5', 'K6']
    assert columns['six']['examples'] == six
    assert columns['six']['top_values'] == [{'value': value, 'count': 14} for value in six]
    assert columns['twenty']['examples'] == [f'g{n}' for n in range(10, 30)]
    assert len(columns['twenty']['top_values']) == 20
    assert columns['six']['examples_complete'] and columns['twenty']['examples_complete']
    assert len(columns['twenty_one']['examples']) == 5
    assert columns['twenty_one']['examples_complete'] is False and columns['twenty_one']['top_values'] == []


def test_blank_values_are_counted_but_are_never_examples(tmp_path: Path):
    profiles, _ = source_tables(
        tmp_path,
        glazes="SELECT * FROM (VALUES ('matte', NULL::VARCHAR), (NULL, NULL), ('gloss', NULL), "
               "(NULL, NULL), ('matte', NULL), (NULL, NULL)) t(finish, remark)",
    )
    finish, remark = profiles['glazes']['columns']
    assert (finish['examples'], finish['examples_complete']) == (['gloss', 'matte'], True)
    assert finish['top_values'] == [{'value': 'None', 'count': 3}, {'value': 'matte', 'count': 2},
                                    {'value': 'gloss', 'count': 1}]
    assert (remark['examples'], remark['examples_complete']) == ([], True)
    assert remark['top_values'] == [{'value': 'None', 'count': 6}]


def test_a_join_with_no_matching_rows_is_not_offered(tmp_path: Path):
    _, links = source_tables(
        tmp_path,
        depots="SELECT * FROM (VALUES ('d1'), ('d2')) t(depot_id)",
        parcels="SELECT * FROM (VALUES ('x1'), ('x2'), (NULL)) t(depot_id)",
        vans="SELECT NULL::BIGINT AS depot_id FROM range(2)",
    )
    assert links == []


def test_a_join_with_some_unmatched_rows_is_offered_with_their_count(tmp_path: Path):
    _, links = source_tables(
        tmp_path,
        depots="SELECT * FROM (VALUES ('d1'), ('d2')) t(depot_id)",
        parcels="SELECT * FROM (VALUES ('d1'), ('d1'), ('x1'), ('x2'), (NULL)) t(depot_id)",
    )
    assert links == [{'from': 'parcels.depot_id', 'to': 'depots.depot_id', 'cardinality': 'many-to-one',
                      'orphan_rows': 2, 'evidence': 'matching name and unique referenced key'}]
