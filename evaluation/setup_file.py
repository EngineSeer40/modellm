"""A setup as a file in setups/, and what a run keeps of it. What a setup may change is in src/setup.py."""

import hashlib
import importlib
import inspect
import json
from pathlib import Path

import yaml

from src.config import ReleaseSettings
from src.context_cost import COST_EXPERIMENT_STAGES
from src.setup import DEFAULT_AGENTS, DEFAULT_PROMPT, Setup
from src.workflow import Check

from .scoring import Run, load_method, read_database

SETUPS = Path(__file__).parent / "setups"
DEFAULT = "default"
LONGEST_NAME = 200  # The name goes into the experiment's metadata.


class _Loader(yaml.SafeLoader):
    """YAML would keep the last of two equal keys and say nothing."""

    def construct_mapping(self, node, deep=False):
        seen = []
        for key_node, _ in node.value:
            # Two merges count too: the later one would silently win. Several go in one, as <<: [*a, *b].
            merge = key_node.tag == "tag:yaml.org,2002:merge"
            key = "<<" if merge else self.construct_object(key_node, deep=True)
            if key in seen:
                raise yaml.constructor.ConstructorError(None, None, f"'{key}' is given twice", key_node.start_mark)
            seen.append(key)
        return super().construct_mapping(node, deep=deep)


def load_setup(name: str, root: Path = SETUPS) -> Setup:
    """The setup in <root>/<name>.yaml, checked, with any prompt file read into it. Its `code` is not part of
    the Setup, which is what a run applies: see `load_code`."""
    return load_setup_and_data(name, root)[0]


def load_setup_and_data(name: str, root: Path = SETUPS) -> tuple[Setup, dict]:
    """The same, and the data it was built from: the file's, with prompt texts in full and without `code`."""
    path, data, refuse = _read_setup(name, root)
    if isinstance(data, dict):
        data.pop("code", None)
    return setup_from_data(data, path.parent, refuse), data or {}


def setup_from_data(data, folder: Path, refuse) -> Setup:
    """The setup that plain data describes, checked as a file's is. A prompt file is looked for in `folder`,
    and its text replaces the name in `data`."""
    agents = data.get("agents") if isinstance(data, dict) else None
    for agent, given in (agents.items() if isinstance(agents, dict) else ()):
        prompt = given.get("prompt") if isinstance(given, dict) else None
        if not isinstance(prompt, str) or prompt == DEFAULT_PROMPT:
            continue
        # One line with no spaces, or one ending like a text file, is a file's name and never the prompt itself.
        line = prompt.strip()
        if len(line.splitlines()) != 1 or (len(line.split()) > 1 and not line.lower().endswith((".txt", ".md"))):
            continue
        file = Path(folder) / line
        if Path(line).name != line or not file.is_file():
            refuse(f"{agent}.prompt names no file beside the setup: {line}")
        given["prompt"] = read_text(file, refuse)

    try:
        setup = Setup.from_data(data)
        for check in (setup.checks or {}).values():
            load_check(check)
    except ValueError as error:
        refuse(str(error))
    return setup


def load_code(name: str, root: Path = SETUPS) -> dict | None:
    """The version of the code a setup names, as code_version.exported takes it; None for today's."""
    _, data, refuse = _read_setup(name, root)
    if isinstance(data, dict) and "code" in data:
        if data["code"] is None:
            refuse("code has no value; leave it out to run today's code")
        return data["code"]
    return None


def _read_setup(name: str, root: Path):
    def refuse(problem: str):
        raise ValueError(f"Setup '{name}': {problem}")

    if not name or Path(name).name != name or len(name) > LONGEST_NAME:
        refuse(f"give the name of a file in {root}, without .yaml")
    path = Path(root) / f"{name}.yaml"
    if not path.is_file():
        there = ", ".join(sorted(file.stem for file in Path(root).glob("*.yaml"))) or "none"
        refuse(f"no file {path}. The setups are: {there}")
    return path, read_yaml(path, refuse), refuse


def read_text(path: Path, refuse) -> str:
    try:
        return path.read_text(encoding="utf-8-sig")
    except (OSError, UnicodeError) as error:
        refuse(f"can't read {path}: {type(error).__name__}")


def read_yaml(path: Path, refuse, loader=_Loader):
    """A YAML file's data, refusing a key given twice."""
    try:
        return yaml.load(read_text(path, refuse), Loader=loader)
    except yaml.YAMLError as error:
        refuse(f"not valid YAML ({error})")


def load_check(name: str):
    """The evaluator module of a check that can act: an evaluator that also has `act`."""
    try:
        module = importlib.import_module(f"evaluation.evaluators.{name}")
        module.VERSION, module.QUESTION, module.evaluate, module.act
    except (ImportError, AttributeError) as error:
        raise ValueError(f"unknown check '{name}', or one that can't act ({error})") from error
    load_method(name, module)
    return module


def acting_checks(setup: Setup, case: dict | None) -> dict[str, Check]:
    """The functions of the checks a setup names, as `run` takes them. Each reads a copy of the record and a
    read-only database."""
    checks = {}
    for point, name in (setup.checks or {}).items():
        module = load_check(name)

        def act(record, database, module=module):
            with read_database(database) as connection:
                return module.act(Run(record, connection, case))

        checks[point] = Check(name, module.VERSION, act)
    return checks


def setup_record(name: str, setup: Setup, settings: ReleaseSettings) -> dict:
    """What evaluation.json holds of a setup, apart from the run's region and limits."""
    # A run of a case never takes the cost experiments from the environment.
    experiments = setup.cost_experiments
    if experiments is None:
        experiments = frozenset(COST_EXPERIMENT_STAGES)
    content, changes = setup.record(settings, experiments)
    files = _tool_files(setup)
    # Of what the agents are given and nothing else: not the name, the region or the run's limits.
    checks = {point: load_check(check).VERSION for point, check in (setup.checks or {}).items()}
    more = {"check_versions": checks} if checks else {}
    identity = json.dumps({"content": content, "tool_files": files, **more}, sort_keys=True)
    return {"name": name, "sha256": _sha256(identity.encode())[:16], "content": content, "changes": changes,
            "tool_files": files, **more}


def changed_things(changes: dict, tool_files: dict) -> dict[str, str]:
    """A short value for each thing that differs from the default. A prompt is its fingerprint and length."""
    things = {}
    for agent, values in (changes.get("agents") or {}).items():
        for key, value in values.items():
            if key == "prompt":
                things[f"{agent}.prompt"] = f"sha256 {_sha256(value.encode())[:16]}, {len(value)} characters"
            elif key == "replace_tools":
                for tool, reference in value.items():
                    # The file first, so that a long reference can be cut without losing it.
                    file = f"file sha256 {tool_files[reference][:16]}, " if reference in tool_files else ""
                    things[f"{agent}.replace_tools.{tool}"] = f"{file}{reference}"
            else:
                things[f"{agent}.{key}"] = ", ".join(value) if isinstance(value, list) else str(value)
    for name in ("code", "code.packages", "code.guards"):
        if name in changes:
            things[name] = changes[name]
    if "cost_experiments" in changes:
        off = sorted(COST_EXPERIMENT_STAGES.keys() - set(changes["cost_experiments"]))
        things["cost_experiments"] = "all off" if len(off) == len(COST_EXPERIMENT_STAGES) else f"off: {', '.join(off)}"
    for gate, state in (changes.get("gates") or {}).items():
        things[f"gates.{gate}"] = state
    for point, check in (changes.get("checks") or {}).items():
        things[f"checks.{point}"] = check
    if "provider" in changes:
        things["provider"] = changes["provider"]
    return things


def _tool_files(setup: Setup) -> dict[str, str]:
    """For each replacement tool, a fingerprint of the file that its function is in."""
    found = {}
    for agent in DEFAULT_AGENTS:
        for reference in (getattr(setup, agent).replace_tools or {}).values():
            module_name, _, function = reference.partition(":")
            module = importlib.import_module(module_name)  # Setup has already built the tool from it.
            try:
                try:
                    file = inspect.getsourcefile(inspect.unwrap(getattr(module, function)))
                except TypeError:  # Not a plain function, such as a partial.
                    file = None
                found[reference] = _sha256(Path(file or module.__file__).read_bytes())
            except (OSError, TypeError) as error:
                raise ValueError(f"The code of the replacement tool {reference} can't be read: "
                                 f"{type(error).__name__}") from error
    return found


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()
