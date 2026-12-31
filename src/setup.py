"""What one run may change about the four agents and the gates; applied to one run, like the settings.

``Setup()`` is today's FactFlow. A setup can't name the run's settings, so their spending, time, call,
upload and storage limits stay as they are. A model that a setup names must have a price in the run's region,
and a profile tied to a geography (``us.``, ``au.``) must be callable from that region.

As plain data, each of ``agents.<name>`` may hold ``model``, ``turn_limit``, ``retry_limit`` and:

- ``prompt``: a whole system prompt in place of today's. ``default`` is today's. The guidance that the
  ``conceptual_guidance`` and ``small_analysis_previews`` experiments add is still added after it.
- ``remove_tools``: names from ``AGENT_TOOLS``.
- ``replace_tools``: a name from ``AGENT_TOOLS`` to ``"module:function"``. The function is given the object
  that holds today's tools, ``DuckDBAnalysisTools`` (``database``, ``model_names``) for the Analyst and
  ``DuckDBResultTools`` (``database``, ``relation``, ``columns``, ``frame``, ``selection``) for the Plotter,
  and returns a Strands tool of the name it replaces. It is also called when the setup is checked, with an
  empty object, so it must only build the tool and leave reading data to the tool's call. The module is
  imported and run, so a setup is trusted as code is.
- ``leave_out``: block names from ``AGENT_BLOCKS``. A block left out is absent from the message. A retry
  without its ``retry`` block still happens, but the agent isn't told what was wrong.
- ``add``: names from ``ADDABLE_BLOCKS``, each sent under its own name.

``gates.<name>``, for the names in ``GATES``, is ``on`` (today's), ``record_only`` (the work goes through, and
the record says what the gate would have done) or ``no_retry`` (the gate's first failure is final). YAML's
bare ``on`` is read as ``on``. In a run, ``state["gate_firings"]`` lists each failure that a gate's state let
through or made final. ``dbt build`` also runs the tests: a test that fails there is final if ``dbt_test`` or
``dbt_build`` is ``no_retry``.

``checks.<point>`` names the check that may act there in an experiment: send that agent's work back with a
reason (at ``plan``, ``models`` and ``results``, within the agent's retry limit) or stop the run. There is none
unless named. The setup holds only the name; ``run`` is given the function, and refuses a setup without it.

``provider`` names who answers the model calls, from ``src/providers``. Left out, it is ``bedrock``, which the
record then doesn't say.
"""

import importlib
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, fields, replace
from pathlib import Path

from .config import ReleaseSettings
from .context_cost import COST_EXPERIMENT_STAGES, configured_cost_experiments
from .points import POINTS
from .providers import DEFAULT_PROVIDER, get_provider
from .usage import PRICES, REGIONAL_PRICES


@dataclass(frozen=True)
class AgentSetup:
    """None leaves today's value."""

    model: str | None = None  # Today's: the deployed model_id; dbt_model_id or plotting_model_id for theirs.
    turn_limit: int | None = None
    retry_limit: int | None = None
    prompt: str | None = None
    remove_tools: tuple[str, ...] | None = None
    replace_tools: dict[str, str] | None = None
    leave_out: tuple[str, ...] | None = None
    add: tuple[str, ...] | None = None


DEFAULT_PROMPT = "default"  # How a record, or a file, says a prompt is today's.
# The offload_analysis experiment previews large results of the tool named query_data, a replacement's too.
# With that tool removed it has nothing to preview, but its retrieval tool is still sent.
AGENT_TOOLS = {
    "modeller": (),
    "dbt_engineer": (),
    "analyst": ("query_data", "plot_guide"),
    "plotter": ("category_counts", "plot_guide"),
}
# What each agent is given: a block's name and the keys of the message that it holds.
AGENT_BLOCKS = {
    "modeller": {
        "request": ("request",),
        "source_profiles": ("profiles",),
        "relationships": ("candidate_relationships",),
        "retry": ("previous_plan_issues", "previous_plan"),
    },
    "dbt_engineer": {
        "plan": ("plan",),
        "source_profiles": ("profiles",),
        "relationships": ("relationships",),
        "retry": ("previous_failure", "previous_implementation"),
    },
    "analyst": {
        "request": ("request",),
        "plan": ("conceptual_plan",),
        "table_schemas": ("validated_schemas",),
        "table_summaries": ("model_summaries",),
        "chart_list": ("available_plots",),
        "limits": ("limits",),
        "retry": ("previous_analysis", "previous_acceptance_error"),
    },
    "plotter": {
        "chart_list": ("available_plots", "available_plot_arguments", "renderer_templates"),
        "chart_brief": ("title", "question", "visualisation_goal", "presentation_selection"),
        "request": ("original_request",),
        "result_description": ("analytical_result",),
    },
}
# What the run holds and the agent isn't given.
ADDABLE_BLOCKS = {
    "modeller": (),
    "dbt_engineer": (),
    "analyst": ("source_profiles", "join_counts", "dbt_explanation"),
    "plotter": ("analyst_warnings",),
}


DEFAULT_AGENTS = {
    "modeller": AgentSetup(retry_limit=1),
    "dbt_engineer": AgentSetup(retry_limit=2),
    "analyst": AgentSetup(retry_limit=2),
    "plotter": AgentSetup(turn_limit=7),  # No retry: a chart that fails is skipped.
}
STAGE_AGENTS = {
    "conceptual modelling": "modeller",
    "generating dbt models": "dbt_engineer",
    "analytical interpretation": "analyst",
    "visualisation generation": "plotter",
}
AGENT_FIELDS = tuple(field.name for field in fields(AgentSetup))

GATE_STATES = ("on", "record_only", "no_retry")
_UNUSABLE = "failed work can't be used"
# Each gate that has a switch, and why it can't be record_only, or None if it can.
GATES = {
    "plan_check": None,
    "dbt_model_list": _UNUSABLE,
    "dbt_compile": _UNUSABLE,
    "dbt_build": _UNUSABLE,
    "dbt_test": _UNUSABLE,
    "built_table_check": None,  # Only repeated keys are let through; a missing column still acts.
    "analysis_acceptance": "a failure undoes all results",
    "requested_chart_check": None,
    "chart_check": "it is what draws the chart",
}
PROTECTED_GATES = ("upload_checks", "sql_safety", "dbt_safety", "database_isolation")


@dataclass(frozen=True)
class Setup:
    modeller: AgentSetup = AgentSetup()
    dbt_engineer: AgentSetup = AgentSetup()
    analyst: AgentSetup = AgentSetup()
    plotter: AgentSetup = AgentSetup()
    # The measures that are on. None: as without a setup, from MODELLM_COST_EXPERIMENTS.
    cost_experiments: frozenset[str] | None = None
    gates: dict[str, str] | None = None  # Holds only the gates that aren't on.
    checks: dict[str, str] | None = None  # Point to the name of the check that may act there.
    provider: str | None = None  # None is Bedrock.

    def __post_init__(self):
        object.__setattr__(self, "gates", _checked_gates(self.gates))
        object.__setattr__(self, "checks", _checked_checks(self.checks))
        if self.provider is not None:
            get_provider(self.provider)  # Refuses an unknown one.
            if self.provider == DEFAULT_PROVIDER:
                object.__setattr__(self, "provider", None)
        for name, default in DEFAULT_AGENTS.items():
            object.__setattr__(self, name, _checked_agent(name, getattr(self, name), default))
        if self.cost_experiments is not None:
            names = self.cost_experiments
            if not isinstance(names, (list, tuple, set, frozenset)) or not all(isinstance(n, str) for n in names):
                raise ValueError("cost_experiments must be a list of names")
            unknown = set(names) - COST_EXPERIMENT_STAGES.keys()
            if unknown:
                raise ValueError(f"Unknown cost experiment: {', '.join(sorted(unknown))}")
            object.__setattr__(self, "cost_experiments", frozenset(names))

    @classmethod
    def from_data(cls, data: dict | None) -> "Setup":
        """Check plain data, such as a YAML file holds, and build the setup. No data is today's FactFlow."""
        data = _mapping("The setup", data)
        _refuse_unknown("", data, ("agents", "cost_experiments", "gates", "checks", "provider"))
        agents = _mapping("agents", data.get("agents"))
        unknown = [str(name) for name in agents if name not in DEFAULT_AGENTS]
        if unknown:
            raise ValueError(f"Unknown agent: {', '.join(unknown)}. The agents are {', '.join(DEFAULT_AGENTS)}")
        values = {}
        for name, given in agents.items():
            given = _mapping(name, given)
            _refuse_unknown(f"{name}.", given, AGENT_FIELDS)
            # An empty value could be read as "no limit", so it is never taken for the default.
            if empty := [key for key, value in given.items() if value is None]:
                raise ValueError(f"{name}.{empty[0]} has no value; leave it out to keep the default")
            values[name] = AgentSetup(**given)
        if "cost_experiments" in data:
            if data["cost_experiments"] is None:
                raise ValueError("cost_experiments has no value; give [] for none, or leave it out")
            values["cost_experiments"] = data["cost_experiments"]
        if "provider" in data and data["provider"] is None:  # Never taken for Bedrock, which bills.
            raise ValueError("provider has no value; leave it out to use Bedrock")
        return cls(gates=data.get("gates"), checks=data.get("checks"), provider=data.get("provider"), **values)

    def model_id(self, stage: str | None, settings: ReleaseSettings) -> str:
        name = STAGE_AGENTS.get(stage)
        if name and getattr(self, name).model:
            return getattr(self, name).model
        own = {"generating dbt models": settings.dbt_model_id, "visualisation generation": settings.plotting_model_id}
        return own.get(stage, settings.model_id)

    def limits(self, name: str) -> dict[str, int] | None:
        """The agent's invocation limits, as the SDK takes them."""
        turns = getattr(self, name).turn_limit
        return None if turns is None else {"turns": turns}

    def gate(self, name: str) -> str:
        return self.gates.get(name, "on")

    def named_models(self) -> dict[str, str | None]:
        """The model that the setup names for each agent."""
        return {name: getattr(self, name).model for name in DEFAULT_AGENTS}

    def check_prices(self, region: str) -> None:
        """Bedrock's price check, for what checks a setup before a run."""
        from .providers import bedrock
        bedrock.check_prices(self.named_models(), region)

    def check_regions(self, region: str) -> None:
        """Bedrock's region check, for what checks a setup before a run."""
        from .providers import bedrock
        bedrock.check_regions(self.named_models(), region)

    def record(self, settings: ReleaseSettings, cost_experiments: frozenset[str]) -> tuple[dict, dict]:
        """The setup of a run in full, as data ``from_data`` takes, and only what differs from the default."""

        def in_full(setup: Setup, experiments: frozenset[str]) -> dict:
            agents = {}
            for stage, name in STAGE_AGENTS.items():
                agent = replace(getattr(setup, name), model=setup.model_id(stage, settings),
                                prompt=getattr(setup, name).prompt or DEFAULT_PROMPT)
                values = {key: getattr(agent, key) for key in AGENT_FIELDS}
                agents[name] = {key: list(value) if isinstance(value, tuple) else value
                                for key, value in values.items() if value is not None}
            gates = {"gates": dict(setup.gates)} if setup.gates else {}
            checks = {"checks": dict(setup.checks)} if setup.checks else {}
            provider = {"provider": setup.provider} if setup.provider else {}
            return {"agents": agents, "cost_experiments": sorted(experiments), **gates, **checks, **provider}

        full = in_full(self, cost_experiments)
        default = in_full(Setup(), configured_cost_experiments(frozenset(COST_EXPERIMENT_STAGES)))
        changes = {}
        for name, agent in full["agents"].items():
            changed = {key: value for key, value in agent.items() if default["agents"][name].get(key) != value}
            if changed:
                changes.setdefault("agents", {})[name] = changed
        if full["cost_experiments"] != default["cost_experiments"]:
            changes["cost_experiments"] = full["cost_experiments"]
        if "gates" in full:
            changes["gates"] = dict(full["gates"])
        if "checks" in full:
            changes["checks"] = dict(full["checks"])
        if "provider" in full:
            changes["provider"] = full["provider"]
        return full, changes


def _checked_agent(name: str, agent: AgentSetup, default: AgentSetup) -> AgentSetup:
    if not isinstance(agent, AgentSetup):
        raise ValueError(f"{name} must be an AgentSetup")
    if agent.model is not None:
        if not isinstance(agent.model, str) or not (
                agent.model in PRICES or any(agent.model == model for model, _ in REGIONAL_PRICES)):
            raise ValueError(f"{name}.model has no price: {agent.model}")
    if name == "plotter" and agent.retry_limit is not None:
        raise ValueError("plotter.retry_limit can't be set: the Plotter has no retry")
    for field, least in (("turn_limit", 1), ("retry_limit", 0)):
        value = getattr(agent, field)
        if value is not None and (type(value) is not int or value < least):
            raise ValueError(f"{name}.{field} must be a whole number of at least {least}, not {value!r}")
    prompt = agent.prompt
    if prompt is not None and (not isinstance(prompt, str) or not prompt.strip()):
        raise ValueError(f"{name}.prompt must be text that isn't empty")
    removed = _checked_names(f"{name}.remove_tools", agent.remove_tools, AGENT_TOOLS[name], "tool")
    left_out = _checked_names(f"{name}.leave_out", agent.leave_out, tuple(AGENT_BLOCKS[name]), "block")
    added = _checked_names(f"{name}.add", agent.add, ADDABLE_BLOCKS[name], "block to add")
    if left_out and len(left_out) == len(AGENT_BLOCKS[name]) and not added:
        raise ValueError(f"{name}.leave_out leaves nothing to send")
    replaced = _mapping(f"{name}.replace_tools", agent.replace_tools)
    _checked_names(f"{name}.replace_tools", list(replaced), AGENT_TOOLS[name], "tool")
    for tool_name, reference in replaced.items():
        if tool_name in (removed or ()):
            raise ValueError(f"{name}: {tool_name} is both removed and replaced")
        replacement_tool(reference, tool_name, _empty_tool_holder(name))
    checked = {**{key: getattr(agent, key) for key in ("model", "turn_limit", "retry_limit")},
               "prompt": None if prompt == DEFAULT_PROMPT else prompt, "remove_tools": removed,
               "replace_tools": dict(replaced) or None, "leave_out": left_out, "add": added}
    return replace(default, **{key: value for key, value in checked.items() if value is not None})


def _checked_gates(given) -> dict[str, str]:
    checked = {}
    for name, state in _mapping("gates", given).items():
        if name in PROTECTED_GATES or name in {item.name for item in fields(ReleaseSettings)}:
            raise ValueError(f"gates.{name} is protected and can't be switched: upload checks, SQL and dbt safety "
                             "rules, database isolation, and spending, time, call and storage limits always apply")
        if name not in GATES:
            raise ValueError(f"Unknown gate: {name}. The gates are {', '.join(GATES)}")
        state = "on" if state is True else state  # YAML reads a bare ``on`` as true.
        if state not in GATE_STATES:
            raise ValueError(f"gates.{name} must be one of {', '.join(GATE_STATES)}, not {state!r}; "
                             "a gate can't be switched off")
        if state == "record_only" and GATES[name]:
            raise ValueError(f"gates.{name} can't be record_only: {GATES[name]}")
        if state != "on":
            checked[name] = state
    return {name: checked[name] for name in GATES if name in checked}


def _checked_checks(given) -> dict[str, str]:
    checks = _mapping("checks", given)
    for point, name in checks.items():
        if point not in POINTS:
            raise ValueError(f"checks: unknown point {point}. The points are {', '.join(POINTS)}")
        if not isinstance(name, str) or not name.isidentifier():
            raise ValueError(f"checks.{point} must be the name of one check, not {name!r}")
    return {point: checks[point] for point in POINTS if point in checks}


def _checked_names(label: str, given, known: tuple[str, ...], kind: str) -> tuple[str, ...] | None:
    """The given names in the order of the known ones, so that order in a file changes nothing."""
    if given is None:
        return None
    if not isinstance(given, (list, tuple)) or not all(isinstance(item, str) for item in given):
        raise ValueError(f"{label} must be a list of names")
    if unknown := [item for item in given if item not in known]:
        choices = ", ".join(known) or "none"
        raise ValueError(f"{label}: unknown {kind} {', '.join(unknown)}. This agent's: {choices}")
    return tuple(item for item in known if item in given) or None


def _empty_tool_holder(name: str):
    """What a replacement is given, without any data, to check it before a run."""
    from .tools.analysis_tools import DuckDBAnalysisTools
    from .tools.result_tools import DuckDBResultTools

    nowhere = Path("no-database")
    return DuckDBAnalysisTools(nowhere, []) if name == "analyst" else DuckDBResultTools(nowhere, "", set())


def replacement_tool(reference: str, name: str, holder):
    """Build the tool that ``"module:function"`` gives in place of the tool ``name``."""
    from strands.types.tools import AgentTool

    module, _, function = reference.partition(":") if isinstance(reference, str) else ("", "", "")
    if not module or not function:
        raise ValueError(f'The replacement for {name} must be named "module:function", not {reference!r}')
    try:
        built = getattr(importlib.import_module(module), function)(holder)
    except Exception as exc:
        raise ValueError(f"The replacement for {name}, {reference}, failed: {type(exc).__name__}: {exc}") from exc
    if not isinstance(built, AgentTool) or built.tool_name != name:
        found = f"a tool named {built.tool_name}" if isinstance(built, AgentTool) else "no Strands tool"
        raise ValueError(f"The replacement for {name}, {reference}, gives {found}")
    return built


def _mapping(label: str, value) -> dict:
    if value is None:  # An empty file or section.
        return {}
    if not isinstance(value, dict):
        raise ValueError(f"{label} must be a mapping")
    return value


def _refuse_unknown(prefix: str, data: dict, known: tuple[str, ...]) -> None:
    settings = {field.name for field in fields(ReleaseSettings)}
    for key in data:
        if key in known:
            continue
        if key in settings:
            raise ValueError(f"{prefix}{key} is one of the run's settings or protected limits; "
                             "a setup can't change it")
        raise ValueError(f"Unknown setup field: {prefix}{key}")


_setup = ContextVar("run_setup", default=None)
_gate_listener = ContextVar("gate_listener", default=None)


@contextmanager
def listening_to_gates(listener):
    """Hear, as ``listener(reason)``, of a gate that fails where the run's record can't be reached."""
    token = _gate_listener.set(listener)
    try:
        yield
    finally:
        _gate_listener.reset(token)


def report_gate(reason: str) -> None:
    if listener := _gate_listener.get():
        listener(reason)


def current_setup() -> Setup:
    return _setup.get() or Setup()


@contextmanager
def use_setup(setup: Setup):
    token = _setup.set(setup)
    try:
        yield setup
    finally:
        _setup.reset(token)
