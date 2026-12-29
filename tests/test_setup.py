"""A setup changes only the run it is given to, and what it can't allow is refused before any model call.

The agents are either the workflow test's stand-ins or the real agent code with only Bedrock scripted.
What is sent is read from that scripted model, or with test_default_setup's capture.
dbt isn't what is tested here, so a stand-in builds the tables, except in one run with the real agent code.
"""

import json
import os
import re
from pathlib import Path
from types import SimpleNamespace

import pytest
import strands.models
import test_default_setup
import yaml
from strands import tool
from test_agent_workflow import workflow_case  # noqa: F401  (the fixture: two sources and fixed agent answers)

from local_model import LocalModel
from src import agents, workflow
from src.config import DEFAULT_MODEL, DEFAULT_PLOTTING_MODEL, ReleaseSettings
from src.context_cost import COST_EXPERIMENT_STAGES
from src.core.prompt import ANALYSIS, CONCEPTUAL_MODEL, DIMENSIONAL_MODEL, PLOTTING
from src.core.prompt.analysis import ANALYSIS_PREVIEW_GUIDANCE
from src.core.prompt.conceptual import CONCEPTUAL_REFERENCE_GUIDANCE
from src.database import connect
from src.setup import AGENT_BLOCKS, GATES, AgentSetup, Setup, current_setup, use_setup
from src.dbt import run_dbt
from src.usage import estimate_usage_cost
from src.workflow import run

MODELS = {
    "modeller": "au.anthropic.claude-sonnet-5",
    "dbt_engineer": "global.anthropic.claude-sonnet-4-6",
    "analyst": "au.anthropic.claude-sonnet-5-5",
    "plotter": "au.anthropic.claude-sonnet-4-6",
}
ALL_EXPERIMENTS = sorted(COST_EXPERIMENT_STAGES)
HOLDERS = []  # What each replacement was given.


def other_query_data(holder):
    HOLDERS.append(holder)

    @tool(name="query_data")
    def query_data(sql: str) -> dict:
        """Run one query."""
        return holder.query_data(sql, 1)

    return query_data


def other_category_counts(holder):
    HOLDERS.append(holder)

    @tool(name="category_counts")
    def category_counts(field: str) -> dict:
        """Count one field."""
        return holder.category_counts(field, 1)

    return category_counts


def misnamed(holder):
    return other_query_data(holder)


def not_a_tool(holder):
    return holder


@pytest.fixture(autouse=True)
def plain_environment(monkeypatch):
    for name in list(os.environ):
        if name.startswith("MODELLM_"):
            monkeypatch.delenv(name)


def stand_in_dbt(monkeypatch) -> list[str]:
    """Build each model straight into DuckDB. A command put in the returned list fails once."""
    failing = []

    def run_dbt(project, command):
        if command in failing:
            failing.remove(command)
            return {"command": command, "ok": False, "output": f"{command} failed"}
        if command == "build":
            profiles = yaml.safe_load((project / "profiles.yml").read_text())
            with connect(Path(profiles["modellm"]["outputs"]["dev"]["path"])) as con:
                for model in sorted((project / "models").glob("*.sql")):
                    query = re.sub(r"\{\{ source\('raw', '(\w+)'\) \}\}", r'raw."\1"', model.read_text())
                    con.execute(f'CREATE OR REPLACE TABLE main."{model.stem}" AS {query}')
        return {"command": command, "ok": True, "output": ""}

    monkeypatch.setattr(workflow, "run_dbt", run_dbt)
    return failing


def answers():
    """What the stand-in agents return, for the Modeller, dbt engineer, Analyst and Plotter."""
    plan = agents.conceptual()
    agents.implement()  # The first proposal of each of these two is faulty.
    agents.analyse()
    return plan, agents.implement(), agents.analyse(), agents.plot(original_request="")


@pytest.fixture
def bedrock(workflow_case, monkeypatch):
    """The real agent code, with a Bedrock model that submits each queued answer."""
    plan, dbt, analysis, chart = answers()
    monkeypatch.undo()  # The real agents and dbt again.
    for name in list(os.environ):
        if name.startswith("MODELLM_"):
            monkeypatch.delenv(name)
    case = SimpleNamespace(paths=workflow_case.paths, root=workflow_case.root, called=[], queued=[], sent=[],
                           good=[("ConceptualPlan", plan), ("DimensionalPlan", dbt),
                                 ("AnalyticalPlan", analysis), ("AcceptedResultPlottingPlan", chart)])

    class ScriptedBedrock(LocalModel):
        def __init__(self, *, model_id, region_name, **config):
            super().__init__()
            self.model_id = model_id
            self.client = SimpleNamespace(meta=SimpleNamespace(region_name=region_name))

        async def stream(self, messages, tool_specs=None, system_prompt=None, **kwargs):
            case.called.append(self.model_id)
            content = messages[0]["content"]
            texts = [json.loads(block["text"]) for block in content if "text" in block]
            assert all(texts), "An empty part was sent"
            case.sent.append({"system": system_prompt, "tools": {spec["name"]: spec for spec in tool_specs},
                              "message": {key: value for part in texts for key, value in part.items()}})
            name, answer = case.queued.pop(0)
            self.submissions = iter([(name, answer.model_dump(mode="json"))])
            async for event in super().stream(messages):
                yield event

    monkeypatch.setattr(strands.models, "BedrockModel", ScriptedBedrock)
    stand_in_dbt(monkeypatch)
    return case


def run_scripted(case, script=None, **kwargs):
    case.called.clear()
    case.sent.clear()
    case.queued[:] = script or case.good
    state = run(case.paths, "Compare accounts", case.root, **kwargs)
    assert state["status"] == "complete", state.get("error")
    assert not case.queued
    return state


def limits_sent(state):
    return [event["detail"]["limits"] for event in state["events"]
            if event["kind"] == "model_call" and event["detail"]["status"] == "started"]


def test_each_agent_is_called_and_priced_with_its_own_model_first_and_retry(bedrock, monkeypatch):
    monkeypatch.setattr(workflow, "run_dbt", run_dbt)  # The real one.
    plan, dbt, analysis, chart = bedrock.good
    bad_plan = plan[1].model_copy(deep=True)
    bad_plan.dimensions[0].source_datasets = ["absent"]
    bad_dbt = dbt[1].model_copy(update={"files": [f for f in dbt[1].files if f.path != "fact_events.sql"]})
    bad_analysis = analysis[1].model_copy(deep=True)
    bad_analysis.analyses[0].query.sql = "SELECT missing FROM main.dim_account"
    script = [(plan[0], bad_plan), plan, (dbt[0], bad_dbt), dbt, (analysis[0], bad_analysis), analysis, chart]
    setup = Setup.from_data({"agents": {name: {"model": model} for name, model in MODELS.items()}})

    state = run_scripted(bedrock, script, setup=setup)

    assert bedrock.called == [MODELS["modeller"]] * 2 + [MODELS["dbt_engineer"]] * 2 \
        + [MODELS["analyst"]] * 2 + [MODELS["plotter"]]
    for agent, model, calls in zip(("Conceptual", "dbt", "Analysis", "Plotting"), MODELS.values(), (2, 2, 2, 1)):
        [used] = [row for row in state["usage"]["agents"] if row["agent"] == agent]
        one = estimate_usage_cost(model, "ap-southeast-2", {"inputTokens": 10, "outputTokens": 10})
        assert (used["models"], used["model_calls"]) == (model, calls)
        assert used["estimated_cost_usd"] == pytest.approx(calls * one)
    assert state["runtime_budget"]["reported_estimated_cost_usd"] == pytest.approx(
        state["usage"]["total"]["estimated_cost_usd"])
    assert state["setup_changes"] == {"agents": {name: {"model": model} for name, model in MODELS.items()}}
    # The deployed settings are recorded as they were.
    assert state["release_settings"]["model_id"] == DEFAULT_MODEL


def test_two_setups_one_after_the_other_leave_nothing_behind(bedrock, monkeypatch):
    # A setup that names cost experiments must not even read this.
    monkeypatch.setenv("MODELLM_COST_EXPERIMENTS", "not-an-experiment")
    first = Setup.from_data({
        "agents": {"modeller": {"model": MODELS["modeller"], "turn_limit": 3},
                   "dbt_engineer": {"turn_limit": 4}, "analyst": {"turn_limit": 5},
                   "plotter": {"turn_limit": 2}},
        "cost_experiments": []})
    second = Setup(analyst=AgentSetup(model=MODELS["analyst"], retry_limit=0),
                   cost_experiments=["conceptual_cache"])

    one = run_scripted(bedrock, setup=first)
    assert bedrock.called == [MODELS["modeller"], DEFAULT_MODEL, DEFAULT_MODEL, DEFAULT_PLOTTING_MODEL]
    two = run_scripted(bedrock, setup=second)
    assert bedrock.called == [DEFAULT_MODEL, DEFAULT_MODEL, MODELS["analyst"], DEFAULT_PLOTTING_MODEL]
    assert os.environ["MODELLM_COST_EXPERIMENTS"] == "not-an-experiment"
    assert current_setup() == Setup()

    assert limits_sent(one) == [{"turns": 3}, {"turns": 4}, {"turns": 5}, {"turns": 2}]
    assert limits_sent(two) == [None, None, None, {"turns": 7}]
    assert (one["cost_experiments"], two["cost_experiments"]) == ([], ["conceptual_cache"])
    assert two["setup"] == {"cost_experiments": ["conceptual_cache"], "agents": {
        "modeller": {"model": DEFAULT_MODEL, "retry_limit": 1, "prompt": "default"},
        "dbt_engineer": {"model": DEFAULT_MODEL, "retry_limit": 2, "prompt": "default"},
        "analyst": {"model": MODELS["analyst"], "retry_limit": 0, "prompt": "default"},
        "plotter": {"model": DEFAULT_PLOTTING_MODEL, "turn_limit": 7, "prompt": "default"}}}
    assert two["setup_changes"] == {"agents": {"analyst": {"model": MODELS["analyst"], "retry_limit": 0}},
                                    "cost_experiments": ["conceptual_cache"]}
    # What is recorded is plain data that makes the same setup again.
    again = Setup.from_data(json.loads(json.dumps(two["setup"])))
    assert again.record(ReleaseSettings(), again.cost_experiments) == (two["setup"], two["setup_changes"])


def test_without_a_setup_the_deployed_environment_still_applies(bedrock, monkeypatch):
    monkeypatch.setenv("MODELLM_COST_EXPERIMENTS", "conceptual_cache")
    monkeypatch.setenv("MODELLM_BEDROCK_MODEL_ID", MODELS["modeller"])
    monkeypatch.setenv("MODELLM_PLOTTING_MODEL_ID", MODELS["plotter"])

    state = run_scripted(bedrock)

    assert bedrock.called == [MODELS["modeller"]] * 3 + [MODELS["plotter"]]
    assert state["cost_experiments"] == state["setup"]["cost_experiments"] == ["conceptual_cache"]
    assert state["setup"]["agents"]["plotter"] == {"model": MODELS["plotter"], "turn_limit": 7,
                                                   "prompt": "default"}
    # The deployed models are the default; the reduced set of cost experiments is not.
    assert state["setup_changes"] == {"cost_experiments": ["conceptual_cache"]}
    monkeypatch.delenv("MODELLM_COST_EXPERIMENTS")
    state = run_scripted(bedrock)
    assert state["setup"]["cost_experiments"] == ALL_EXPERIMENTS and state["setup_changes"] == {}


def attempts_of(agent, monkeypatch, case, setup=None):
    """How often the agent is called when its work is never acceptable."""
    plan, dbt, analysis, _ = answers()
    stand_in_dbt(monkeypatch)
    plan.dimensions[0].source_datasets = ["absent"] if agent == "conceptual" else ["accounts"]
    dbt.files = [f for f in dbt.files if agent != "implement" or f.path != "fact_events.sql"]
    if agent == "analyse":
        analysis.analyses[0].query.sql = "SELECT missing FROM main.dim_account"
    calls = []
    proposals = {"conceptual": plan, "implement": dbt, "analyse": analysis}
    for name, proposal in proposals.items():
        def stand_in(*args, _name=name, _proposal=proposal, **kwargs):
            if _name == agent:
                calls.append(_name)
            return _proposal.model_copy(deep=True)
        monkeypatch.setattr(agents, name, stand_in)
    state = run(case.paths, "Compare accounts", case.root, setup=setup)
    assert state["status"] == "failed"
    return len(calls)


@pytest.mark.parametrize(("agent", "name", "today"), [
    ("conceptual", "modeller", 2), ("implement", "dbt_engineer", 3), ("analyse", "analyst", 3)])
def test_retry_limits_are_todays_unless_the_setup_changes_them(
        agent, name, today, workflow_case, monkeypatch):
    assert attempts_of(agent, monkeypatch, workflow_case) == today
    for retries in (0, today):
        setup = Setup.from_data({"agents": {name: {"retry_limit": retries}}})
        assert attempts_of(agent, monkeypatch, workflow_case, setup) == retries + 1


@pytest.mark.parametrize(("data", "message"), [
    ({"agents": {"finder": {}}}, "Unknown agent: finder"),
    ({"switches": {}}, "Unknown setup field: switches"),
    ({"agents": {"analyst": {"temperature": 1}}}, "Unknown setup field: analyst.temperature"),
    ({"cost_experiments": ["cheaper"]}, "Unknown cost experiment: cheaper"),
    ({"cost_experiments": "conceptual_cache"}, "must be a list"),
    ({"cost_experiments": None}, "cost_experiments has no value"),
    ({"agents": {"analyst": {"model": "some.unpriced-model"}}}, "analyst.model has no price: some.unpriced-model"),
    ({"agents": {"analyst": {"model": 5}}}, "analyst.model has no price"),
    ({"agents": {"plotter": {"retry_limit": 1}}}, "the Plotter has no retry"),
    ({"agents": {"plotter": {"turn_limit": None}}}, "plotter.turn_limit has no value"),
    ({"agents": {"modeller": {"turn_limit": 0}}}, "modeller.turn_limit must be a whole number of at least 1"),
    ({"agents": {"modeller": {"turn_limit": 2.5}}}, "modeller.turn_limit must be a whole number"),
    ({"agents": {"modeller": {"retry_limit": -1}}}, "modeller.retry_limit must be a whole number of at least 0"),
    ({"agents": {"modeller": {"retry_limit": True}}}, "modeller.retry_limit must be a whole number"),
    ({"max_cost_usd": 100}, "max_cost_usd is one of the run's settings or protected limits"),
    ({"agents": {"analyst": {"max_model_calls": 100}}}, "analyst.max_model_calls is one of the run's settings"),
    ({"agents": ["analyst"]}, "agents must be a mapping"),
    (["agents"], "The setup must be a mapping"),
])
def test_a_bad_setup_is_refused_when_it_is_built(data, message):
    with pytest.raises(ValueError, match=message):
        Setup.from_data(data)


def test_no_data_is_the_default_and_a_model_unpriced_in_the_region_stops_the_run(tmp_path, monkeypatch):
    assert Setup.from_data(None) == Setup.from_data({}) == Setup.from_data({"agents": {"analyst": None}}) == Setup()

    def forbidden(*args, **kwargs):
        raise AssertionError("No agent may be called")

    for agent in ("conceptual", "implement", "analyse", "plot"):
        monkeypatch.setattr(agents, agent, forbidden)
    source = tmp_path / "events.csv"
    source.write_text("event_id\n1\n")
    setup = Setup.from_data({"agents": {"modeller": {"model": "mistral.mistral-large-3-675b-instruct"}}})
    with pytest.raises(ValueError, match="modeller.model has no price in us-east-1"):
        run([source], "Count events", tmp_path / "runs", settings=ReleaseSettings(region="us-east-1"), setup=setup)
    assert not (tmp_path / "runs").exists()


@pytest.mark.parametrize(("model", "region", "called"), [
    ("us.anthropic.claude-sonnet-5", "ap-southeast-2", False),
    ("au.anthropic.claude-sonnet-5", "us-east-1", False),
    ("us.anthropic.claude-sonnet-5", "us-west-2", True),
    ("au.anthropic.claude-sonnet-5", "ap-southeast-4", True),
    ("global.anthropic.claude-sonnet-5", "eu-west-1", True),
    ("mistral.mistral-large-3-675b-instruct", "ap-southeast-2", True)])
def test_a_named_profile_must_be_callable_from_the_runs_region(tmp_path, model, region, called):
    setup = Setup.from_data({"agents": {"analyst": {"model": model}}})
    if called:
        setup.check_regions(region)
        return
    source = tmp_path / "events.csv"
    source.write_text("event_id\n1\n")
    with pytest.raises(ValueError, match=f"analyst.model can't be called from {region}"):
        run([source], "Count events", tmp_path / "runs", settings=ReleaseSettings(region=region), setup=setup)
    assert not (tmp_path / "runs").exists()


AGENTS = ("modeller", "dbt_engineer", "analyst", "plotter")  # The order a run without retries calls them.


def sent_by_agent(case, setup=None):
    state = run_scripted(case, setup=setup)
    return state, dict(zip(AGENTS, list(case.sent), strict=True))


def test_a_changed_prompt_is_all_that_differs_and_is_stored(bedrock):
    prompts = {name: f"You are the {name}." for name in AGENTS}
    setup = Setup.from_data({"agents": {name: {"prompt": text} for name, text in prompts.items()}})
    _, today = sent_by_agent(bedrock)
    state, sent = sent_by_agent(bedrock, setup)

    # The two experiments that add guidance still do.
    guidance = {"modeller": CONCEPTUAL_REFERENCE_GUIDANCE, "analyst": ANALYSIS_PREVIEW_GUIDANCE}
    originals = {"modeller": CONCEPTUAL_MODEL, "dbt_engineer": DIMENSIONAL_MODEL, "analyst": ANALYSIS,
                 "plotter": PLOTTING}
    for name in AGENTS:
        assert today[name]["system"] == originals[name] + guidance.get(name, "")
        assert sent[name] == {**today[name], "system": prompts[name] + guidance.get(name, "")}
        assert state["setup"]["agents"][name]["prompt"] == prompts[name]
    assert state["setup_changes"] == {"agents": {name: {"prompt": text} for name, text in prompts.items()}}

    setup = Setup.from_data({"agents": {"analyst": {"prompt": prompts["analyst"]}}, "cost_experiments": []})
    state, sent = sent_by_agent(bedrock, setup)
    assert sent["analyst"]["system"] == prompts["analyst"]
    assert sent["modeller"]["system"] == CONCEPTUAL_MODEL
    assert state["setup"]["agents"]["modeller"]["prompt"] == "default"
    assert Setup.from_data({"agents": {"modeller": {"prompt": "default"}}}) == Setup()


@pytest.mark.parametrize(("agent", "name"), [
    ("analyst", "query_data"), ("analyst", "plot_guide"),
    ("plotter", "category_counts"), ("plotter", "plot_guide")])
def test_a_removed_tool_is_all_that_is_missing(monkeypatch, tmp_path, agent, name):
    today = captured_with(monkeypatch, tmp_path, Setup())
    setup = Setup.from_data({"agents": {agent: {"remove_tools": [name]}}})
    found = captured_with(monkeypatch, tmp_path, setup)

    for call, parts in found.items():
        expected = dict(today[call])
        if call.removesuffix("_retry") == agent:
            # With offloading on, its retrieval tool stays even without query_data.
            expected["tools_and_output_format"] = [
                spec for spec in expected["tools_and_output_format"] if spec["name"] != name]
            assert len(expected["tools_and_output_format"]) == len(today[call]["tools_and_output_format"]) - 1
        assert parts == expected, call
    assert setup.record(ReleaseSettings(), frozenset(ALL_EXPERIMENTS))[1] == {
        "agents": {agent: {"remove_tools": [name]}}}


@pytest.mark.parametrize(("agent", "name"), [("analyst", "query_data"), ("plotter", "category_counts")])
def test_a_replaced_tool_is_all_that_differs_and_is_given_the_runs_data(bedrock, agent, name):
    reference = f"test_setup:other_{name}"
    _, today = sent_by_agent(bedrock)
    setup = Setup.from_data({"agents": {agent: {"replace_tools": {name: reference}}}})
    HOLDERS.clear()
    state, sent = sent_by_agent(bedrock, setup)

    replaced = sent[agent]["tools"][name]
    assert replaced != today[agent]["tools"][name] and replaced["name"] == name
    assert sent == {**today, agent: {**today[agent], "tools": {**today[agent]["tools"], name: replaced}}}
    assert list(sent[agent]["tools"]) == list(today[agent]["tools"])
    assert Path(HOLDERS[-1].database).resolve() == (Path(state["run_dir"]) / "modellm.duckdb").resolve()
    assert state["setup_changes"] == {"agents": {agent: {"replace_tools": {name: reference}}}}


def captured_with(monkeypatch, directory, setup):
    """test_default_setup's calls, first and retry, with each message as one mapping."""
    with monkeypatch.context() as patch, use_setup(setup):
        found = test_default_setup.capture(patch, directory)
    for parts in found.values():
        if isinstance(parts["messages"], list):  # A retry's unchanged parts are only named.
            texts = [block["text"] for block in parts["messages"][0]["content"] if "text" in block]
            merged = {}
            for text in texts:
                part = text["sent_as_json_text"] if "sent_as_json_text" in text else json.loads(
                    "\n".join(text["sent_as_lines"]) if isinstance(text, dict) else text)
                assert part, "An empty part was sent"
                merged.update(part)
            parts["messages"] = merged
    for name in list(found):
        if name.endswith("_retry"):
            first = found[name.removesuffix("_retry")]
            found[name] = {key: first[key] if value == f"same as {name.removesuffix('_retry')}" else value
                           for key, value in found[name].items()}
    return found


def test_a_block_left_out_is_all_that_is_missing_on_the_first_call_and_the_retry(monkeypatch, tmp_path):
    today = captured_with(monkeypatch, tmp_path, Setup())
    # The documented blocks are the whole of each message.
    for agent, blocks in AGENT_BLOCKS.items():
        assert sorted(today[agent]["messages"]) == sorted(key for keys in blocks.values() for key in keys)
    for index in range(max(map(len, AGENT_BLOCKS.values()))):
        chosen = {agent: list(blocks)[index] for agent, blocks in AGENT_BLOCKS.items() if index < len(blocks)}
        setup = Setup.from_data({"agents": {agent: {"leave_out": [block]} for agent, block in chosen.items()}})
        found = captured_with(monkeypatch, tmp_path, setup)
        for call, parts in found.items():
            agent = call.removesuffix("_retry")
            keys = AGENT_BLOCKS[agent][chosen[agent]] if agent in chosen else ()
            assert parts == {**today[call], "messages": {
                key: value for key, value in today[call]["messages"].items() if key not in keys}}, (call, keys)


@pytest.mark.parametrize("experiments", [ALL_EXPERIMENTS, []])
def test_an_added_block_is_all_that_differs_and_holds_what_the_run_holds(bedrock, experiments):
    added = {"analyst": ["source_profiles", "join_counts", "dbt_explanation"], "plotter": ["analyst_warnings"]}
    _, today = sent_by_agent(bedrock, Setup(cost_experiments=experiments))
    setup = Setup.from_data({"agents": {name: {"add": blocks} for name, blocks in added.items()},
                             "cost_experiments": experiments})
    state, sent = sent_by_agent(bedrock, setup)

    held = {"source_profiles": state["profiles"], "join_counts": state["relationships"],
            "dbt_explanation": state["dbt_explanation"], "analyst_warnings": state["analysis"]["warnings"]}
    for agent in AGENTS:
        expected = {key: json.loads(json.dumps(held[key], default=str)) for key in added.get(agent, [])}
        assert sent[agent] == {**today[agent], "message": {**today[agent]["message"], **expected}}
    assert state["setup"]["agents"]["analyst"]["add"] == added["analyst"]


def test_retries_keep_every_change_and_the_record_makes_the_same_setup(bedrock):
    plan, dbt, analysis, chart = bedrock.good
    bad_plan = plan[1].model_copy(deep=True)
    bad_plan.dimensions[0].source_datasets = ["absent"]
    bad_dbt = dbt[1].model_copy(update={"files": [f for f in dbt[1].files if f.path != "fact_events.sql"]})
    bad_analysis = analysis[1].model_copy(deep=True)
    bad_analysis.analyses[0].query.sql = "SELECT missing FROM main.dim_account"
    script = [(plan[0], bad_plan), plan, (dbt[0], bad_dbt), dbt, (analysis[0], bad_analysis), analysis, chart]
    setup = Setup.from_data({"agents": {
        "modeller": {"leave_out": ["retry"], "prompt": "Model it."},
        "dbt_engineer": {"leave_out": ["retry"]},
        "analyst": {"leave_out": ["retry", "request"], "add": ["join_counts"], "remove_tools": ["plot_guide"],
                    "replace_tools": {"query_data": "test_setup:other_query_data"}},
        "plotter": {"leave_out": ["chart_list"]}}})

    state = run_scripted(bedrock, script, setup=setup)

    first, again, dbt_first, dbt_again, analyst_first, analyst_again, plotter = bedrock.sent
    assert first == again and dbt_first == dbt_again and analyst_first == analyst_again
    assert "request" not in analyst_again["message"] and "join_counts" in analyst_again["message"]
    assert "plot_guide" not in analyst_again["tools"] and "available_plots" not in plotter["message"]
    assert [item["status"] for item in state["analysis_attempts"]] == ["rejected", "accepted"]

    remade = Setup.from_data(json.loads(json.dumps(state["setup"])))
    assert remade.record(ReleaseSettings(), remade.cost_experiments) == (state["setup"], state["setup_changes"])


@pytest.mark.parametrize(("agent", "given", "message"), [
    ("modeller", {"prompt": ""}, "modeller.prompt must be text"),
    ("modeller", {"prompt": "  \n"}, "modeller.prompt must be text"),
    ("modeller", {"prompt": ["a"]}, "modeller.prompt must be text"),
    ("analyst", {"prompt": None}, "analyst.prompt has no value"),
    ("modeller", {"remove_tools": ["query_data"]}, "unknown tool query_data. This agent's: none"),
    ("plotter", {"remove_tools": ["query_data"]}, "unknown tool query_data"),
    ("analyst", {"remove_tools": "query_data"}, "analyst.remove_tools must be a list"),
    ("analyst", {"replace_tools": {"category_counts": "test_setup:other_category_counts"}},
     "unknown tool category_counts"),
    ("analyst", {"replace_tools": ["query_data"]}, "analyst.replace_tools must be a mapping"),
    ("analyst", {"replace_tools": {"query_data": "test_setup"}}, 'must be named "module:function"'),
    ("analyst", {"replace_tools": {"query_data": None}}, 'must be named "module:function"'),
    ("analyst", {"replace_tools": {"query_data": "no_such_module:f"}}, "ModuleNotFoundError"),
    ("analyst", {"replace_tools": {"query_data": "test_setup:absent"}}, "AttributeError"),
    ("analyst", {"replace_tools": {"query_data": "test_setup:not_a_tool"}}, "gives no Strands tool"),
    ("analyst", {"replace_tools": {"plot_guide": "test_setup:misnamed"}}, "gives a tool named query_data"),
    ("analyst", {"remove_tools": ["query_data"], "replace_tools": {"query_data": "test_setup:other_query_data"}},
     "both removed and replaced"),
    ("analyst", {"leave_out": ["profiles"]}, "unknown block profiles"),
    ("plotter", {"leave_out": ["retry"]}, "unknown block retry"),
    ("analyst", {"add": ["analyst_warnings"]}, "unknown block to add analyst_warnings"),
    ("analyst", {"add": ["request"]}, "unknown block to add request"),
    ("modeller", {"add": ["join_counts"]}, "This agent's: none"),
    ("modeller", {"leave_out": list(AGENT_BLOCKS["modeller"])}, "leaves nothing to send"),
])
def test_a_bad_prompt_tool_or_block_is_refused(agent, given, message):
    with pytest.raises(ValueError, match=message):
        Setup.from_data({"agents": {agent: given}})


def test_an_addition_the_caller_did_not_pass_stops_that_call(monkeypatch):
    monkeypatch.setattr(agents, "invoke", lambda *args, **kwargs: pytest.fail("No model call"))
    setup = Setup.from_data({"agents": {"plotter": {"add": ["analyst_warnings"]}}})
    with use_setup(setup), pytest.raises(ValueError, match="holds no analyst_warnings"):
        agents._sent("plotter", {})


@pytest.fixture
def stand_ins(workflow_case, monkeypatch):
    """Stand-in agents whose work passes every gate, until a test spoils a part of it."""
    plan, dbt, analysis, chart = answers()
    case = SimpleNamespace(paths=workflow_case.paths, root=workflow_case.root, plan=plan, dbt=dbt,
                           analysis=analysis, chart=chart, calls=[], failing=stand_in_dbt(monkeypatch))

    def stand_in(name, field):
        def agent(*args, **kwargs):
            case.calls.append(name)
            return getattr(case, field).model_copy(deep=True)
        monkeypatch.setattr(agents, name, agent)

    for name, field in (("conceptual", "plan"), ("implement", "dbt"), ("analyse", "analysis"), ("plot", "chart")):
        stand_in(name, field)
    return case


def gated_run(case, gates=None):
    case.calls.clear()
    return run(case.paths, "Compare accounts", case.root, setup=Setup(gates=gates))


def fired(state):
    return [(item["gate"], item["state"], item["agent"], item["attempt"], item["would_have"])
            for item in state.get("gate_firings", [])]


def contract_checks(state):
    return [event["stage"] for event in state["events"] if event["kind"] == "contract_check"]


def saved(state):
    return json.loads((Path(state["run_dir"]) / "result.json").read_text())


def spoil_dbt_model_list(case):
    case.dbt.files = [f for f in case.dbt.files if f.path != "fact_events.sql"]


def omit_column(case):
    [events] = [f for f in case.dbt.files if f.path == "fact_events.sql"]
    events.content = events.content.replace(", amount FROM", " FROM")


def repeat_keys(case):
    case.plan.facts[0].grain_key_fields = ["account_key"]  # One account has two events.


def test_record_only_lets_the_work_through_and_says_what_the_gate_would_have_done(stand_ins):
    stand_ins.plan.dimensions[0].source_datasets = ["absent"]
    repeat_keys(stand_ins)

    state = gated_run(stand_ins, {"plan_check": "record_only", "built_table_check": "record_only"})

    assert state["status"] == "complete", state.get("error")
    assert stand_ins.calls == ["conceptual", "implement", "analyse", "plot"]
    assert fired(state) == [("plan_check", "record_only", "modeller", 1, "sent it back"),
                            ("built_table_check", "record_only", "dbt_engineer", 1, "sent it back")]
    plan_firing, table_firing = state["gate_firings"]
    assert "absent" in plan_firing["reason"] and "fact_events duplicates declared grain keys" in table_firing["reason"]
    assert [item["status"] for item in state["conceptual_attempts"] + state["dbt_attempts"]] == ["accepted"] * 2
    assert state["conceptual_attempts"][0]["issues"]
    # Nothing says that a check passed when it didn't.
    assert not {"conceptual modelling", "dbt compile/build/test"} & set(contract_checks(state))
    assert saved(state)["gate_firings"] == state["gate_firings"]
    assert state["setup"]["gates"] == state["setup_changes"]["gates"] == {
        "plan_check": "record_only", "built_table_check": "record_only"}


def test_a_missing_column_still_acts_when_the_built_table_check_only_records(stand_ins):
    repeat_keys(stand_ins)
    omit_column(stand_ins)

    state = gated_run(stand_ins, {"built_table_check": "record_only"})

    assert state["status"] == "failed" and stand_ins.calls.count("implement") == 3
    assert "omits planned outputs" in state["error"] and "duplicates" not in state["error"]
    assert [item["attempt"] for item in state["gate_firings"]] == [1, 2, 3]
    assert [item["would_have"] for item in state["gate_firings"]] == ["sent it back"] * 2 + ["stopped the run"]


@pytest.mark.parametrize(("gate", "spoil", "agent", "calls"), [
    ("plan_check", lambda case: setattr(case.plan.dimensions[0], "source_datasets", ["absent"]),
     "modeller", "conceptual"),
    ("dbt_model_list", spoil_dbt_model_list, "dbt_engineer", "implement"),
    ("dbt_compile", lambda case: case.failing.append("compile"), "dbt_engineer", "implement"),
    ("dbt_build", lambda case: case.failing.append("build"), "dbt_engineer", "implement"),
    ("dbt_test", lambda case: case.failing.append("test"), "dbt_engineer", "implement"),
    ("built_table_check", omit_column, "dbt_engineer", "implement"),
    ("analysis_acceptance",
     lambda case: setattr(case.analysis.analyses[0].query, "sql", "SELECT missing FROM main.dim_account"),
     "analyst", "analyse")])
def test_with_no_retry_the_first_failure_is_final(stand_ins, gate, spoil, agent, calls):
    spoil(stand_ins)

    state = gated_run(stand_ins, {gate: "no_retry"})

    assert state["status"] == "failed" and stand_ins.calls.count(calls) == 1
    assert fired(state) == [(gate, "no_retry", agent, 1, "sent it back")]
    assert state["gate_firings"][0]["reason"]
    assert not any(event["kind"] == "repair" for event in state["events"])


def test_no_retry_on_one_gate_takes_no_retry_from_another(stand_ins):
    stand_ins.failing.extend(["build", "test"])
    state = gated_run(stand_ins, {"dbt_compile": "no_retry", "plan_check": "no_retry"})
    assert state["status"] == "complete", state.get("error")
    assert stand_ins.calls.count("implement") == 3 and "gate_firings" not in state

    # The gate's own first failure is final, at whatever attempt it comes.
    stand_ins.failing.extend(["compile", "build"])
    state = gated_run(stand_ins, {"dbt_build": "no_retry"})
    assert state["status"] == "failed" and stand_ins.calls.count("implement") == 2
    assert fired(state) == [("dbt_build", "no_retry", "dbt_engineer", 2, "sent it back")]

    # The agent's retry limit still holds for a gate that is on.
    stand_ins.failing.append("build")
    setup = Setup(dbt_engineer=AgentSetup(retry_limit=0), gates={"dbt_compile": "no_retry"})
    state = run(stand_ins.paths, "Compare accounts", stand_ins.root, setup=setup)
    assert state["status"] == "failed" and "after 0 repairs" in state["error"]


def test_with_no_retry_a_test_that_fails_inside_dbt_build_is_final(bedrock, monkeypatch):
    monkeypatch.setattr(workflow, "run_dbt", run_dbt)  # The real one: its build runs the tests.
    plan, dbt = bedrock.good[:2]
    repeated = dbt[1].model_copy(deep=True)
    [events] = [f for f in repeated.files if f.path == "fact_events.sql"]
    events.content = f"{events.content} UNION ALL {events.content}"

    bedrock.queued[:] = [plan, (dbt[0], repeated)]

    state = run(bedrock.paths, "Compare accounts", bedrock.root, setup=Setup.from_data({"gates": {"dbt_test": "no_retry"}}))

    assert state["status"] == "failed" and "dbt_test allows no retry" in state["error"]
    assert fired(state) == [("dbt_test", "no_retry", "dbt_engineer", 1, "sent it back")]


@pytest.mark.parametrize("gate_state", ["on", "record_only", "no_retry"])
def test_the_requested_chart_check(bedrock, gate_state):
    plan, dbt, analysis, chart = bedrock.good
    asked = analysis[1].model_copy(deep=True)
    asked.analyses[0] = type(asked.analyses[0]).model_validate({
        **asked.analyses[0].model_dump(),
        "requested_plot": {"plot": "bar", "columns": {"x": "absent", "y": "total_amount"}, "unmet": None}})
    corrections = 2 if gate_state == "on" else 0  # The third submission goes through unchecked.
    script = [plan, dbt, *[(analysis[0], asked)] * (corrections + 1), chart]

    state = run_scripted(bedrock, script, setup=Setup(gates={"requested_chart_check": gate_state}))

    assert len(bedrock.called) == len(script)
    if gate_state == "on":
        assert "gate_firings" not in state
    else:
        assert fired(state) == [("requested_chart_check", gate_state, "analyst", 1, "sent it back")]
        assert "cannot draw" in state["gate_firings"][0]["reason"]


@pytest.mark.parametrize("gate_state", ["on", "no_retry"])
def test_the_chart_check(bedrock, gate_state):
    plan, dbt, analysis, chart = bedrock.good
    bad = chart[1].model_copy(update={"columns": {"x": "absent", "y": "total_amount"}})
    corrected = [chart] if gate_state == "on" else []

    state = run_scripted(bedrock, [plan, dbt, analysis, (chart[0], bad), *corrected],
                         setup=Setup(gates={"chart_check": gate_state}))

    if gate_state == "on":
        assert len(state["charts"]) == 1 and "gate_firings" not in state
    else:
        assert state["charts"] == [] and [item["status"] for item in state["plot_attempts"]] == ["skipped"]
        assert state["plot_attempts"][0]["plot"]["columns"]["x"] == "absent"
        assert fired(state) == [("chart_check", "no_retry", "plotter", 1, "sent it back")]
        [firing] = state["gate_firings"]
        assert firing["result_index"] == 0 and "missing accepted-result column" in firing["reason"]


def test_gates_left_on_record_nothing_new(stand_ins):
    stand_ins.failing.append("build")
    every_gate_on = Setup.from_data(yaml.safe_load(
        "gates:\n" + "".join(f"  {name}: on\n" for name in GATES)))  # YAML reads each as true.
    assert every_gate_on == Setup()

    state = run(stand_ins.paths, "Compare accounts", stand_ins.root, setup=every_gate_on)

    assert state["status"] == "complete" and state["repair_attempts"] == 1
    assert "gate_firings" not in state and "gates" not in state["setup"] and state["setup_changes"] == {}
    assert contract_checks(state).count("dbt compile/build/test") == 1


@pytest.mark.parametrize(("gates", "message"), [
    *[({name: "record_only"}, f"gates.{name} can't be record_only: {reason}")
      for name, reason in GATES.items() if reason],
    ({"plan_check": False}, "a gate can't be switched off"),
    ({"plan_check": "off"}, "must be one of on, record_only, no_retry"),
    ({"plan_check": None}, "must be one of"),
    ({"finding_check": "no_retry"}, "Unknown gate: finding_check"),
    ({"upload_checks": "record_only"}, "gates.upload_checks is protected"),
    ({"sql_safety": "no_retry"}, "gates.sql_safety is protected"),
    ({"dbt_safety": "on"}, "gates.dbt_safety is protected"),
    ({"database_isolation": "record_only"}, "gates.database_isolation is protected"),
    ({"max_cost_usd": "record_only"}, "gates.max_cost_usd is protected"),
    ({"max_model_calls": "no_retry"}, "gates.max_model_calls is protected"),
    (["plan_check"], "gates must be a mapping"),
])
def test_an_impossible_unknown_or_protected_gate_is_refused(gates, message):
    with pytest.raises(ValueError, match=message):
        Setup.from_data({"gates": gates})


def test_the_record_of_gates_makes_the_same_setup():
    setup = Setup.from_data({"gates": {"chart_check": "no_retry", "plan_check": "record_only"}})
    record = setup.record(ReleaseSettings(), frozenset(ALL_EXPERIMENTS))
    assert list(record[0]["gates"]) == ["plan_check", "chart_check"]
    remade = Setup.from_data(json.loads(json.dumps(record[0])))
    assert remade.gates == setup.gates and remade.record(ReleaseSettings(), frozenset(ALL_EXPERIMENTS)) == record
