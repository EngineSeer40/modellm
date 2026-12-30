"""Running another version of the code. The version's own process runs, with real dbt and stand-in agents that
are part of the version: appended to its src/agents.py. No model is ever called and nothing is sent."""

import difflib
import json
import os
import shutil
import signal
import subprocess
import sys
import time
from pathlib import Path
from types import ModuleType

import pytest
from langfuse._client.propagation import _propagate_attributes
from opentelemetry import trace

from evaluation import code_version, running
from evaluation.__main__ import main
from evaluation.tests.test_run import NAME, proposals

REPO = Path(__file__).resolve().parents[2]
OLD = "82c43fa1b034e5df80184afda8fac07db12e5e94"  # The last commit before setups, part-runs and checks.

# Fits any version: each agent notes what it saw, reports one model call and returns a fixed proposal.
STAND_INS = '''

import json as _json, os as _os, sys as _sys, time as _time, types as _types
import boto3 as _boto3


def _refuse(*args, **kwargs):
    raise AssertionError("A stand-in run made an AWS client")


_boto3.session.Session.client = _refuse


def _scripted(stage, proposal):
    def call(*args, **kwargs):
        import importlib.util
        from opentelemetry import trace
        from .config import current_settings
        from .execution import current_budget
        emit = next(a for a in args if callable(a))
        settings = current_settings()
        from langfuse._client.propagation import _get_propagated_attributes_from_context
        from opentelemetry import context as _context
        with open(_os.environ["TEST_MARKER"], "a") as marker:
            marker.write(_json.dumps({
                "stage": stage, "pid": _os.getpid(), "src": __file__, "path": _sys.path,
                "leaked": importlib.util.find_spec("src.leaked") is not None,
                "carried": _get_propagated_attributes_from_context(_context.get_current()),
                "public": _os.environ.get("MODELLM_LANGFUSE_PUBLIC"), "cost": settings.max_cost_usd,
                "trace": trace.get_current_span().get_span_context().trace_id}) + "\\n")
        if _os.environ.get("TEST_HANG"):
            _time.sleep(600)
        model = settings.plotting_model_id if stage == "visualisation generation" else settings.model_id
        tokens = int(_os.environ.get("TEST_TOKENS", "1000"))
        current_budget().before_model()
        current_budget().record_response({"metadata": {"usage": {"inputTokens": tokens, "outputTokens": tokens}}},
                                         model, settings.region)
        emit(stage, "model_call", "Calling", {"call_id": stage, "model_id": model, "region": settings.region,
                                              "status": "started"})
        kind = getattr(_contracts, proposal[0])
        return kind.model_validate_json(proposal[1])
    return call


from .core import contracts as _contracts
for _name, _stage, _proposal in zip(("conceptual", "implement", "analyse", "plot"), (
        "conceptual modelling", "generating dbt models", "analytical interpretation", "visualisation generation"),
        PROPOSALS):
    globals()[_name] = _scripted(_stage, _proposal)

_check = _types.ModuleType("evaluation.evaluators.test_stop")
_check.VERSION, _check.QUESTION, _check.METHOD = 1, "Stop?", {"sources": {}, "own": "A test."}
_check.evaluate = lambda run: iter(())
_check.act = lambda run: ("stop", "enough for a test")
_sys.modules[_check.__name__] = _check
'''


def stand_ins() -> str:
    given = tuple((type(one).__name__, one.model_dump_json()) for one in proposals())
    return STAND_INS.replace("PROPOSALS):", f"{given!r}):")


def git(repo: Path, *args) -> bytes:
    who = ["-c", "user.name=test", "-c", "user.email=test@example.invalid", "-c", "commit.gpgsign=false"]
    return subprocess.run(["git", *who, *args], cwd=repo, check=True, capture_output=True).stdout


def patch_of(before: str, after: str, path: str) -> str:
    old = "/dev/null" if not before else f"a/{path}"
    return "".join(difflib.unified_diff(before.splitlines(True), after.splitlines(True), old, f"b/{path}"))


def state_of(repo: Path) -> tuple:
    """Everything Git holds that an export could disturb."""
    return (git(repo, "--no-optional-locks", "status", "--porcelain", "-uall"), (repo / ".git/index").read_bytes(),
            git(repo, "rev-parse", "HEAD"), git(repo, "for-each-ref"), git(repo, "worktree", "list"),
            git(repo, "stash", "list"))


@pytest.fixture(scope="module")
def made(tmp_path_factory):
    """A small repository: the product as it is, then with stand-in agents. Its working folder then goes its
    own way, with a changed file and an untracked one that would both be noticed if they ran."""
    repo = tmp_path_factory.mktemp("made")
    shutil.copytree(REPO / "src", repo / "src", ignore=shutil.ignore_patterns("__pycache__"))
    for name in ("app.py", "pyproject.toml", "uv.lock"):
        shutil.copyfile(REPO / name, repo / name)
    git(repo, "init", "-q")
    git(repo, "add", "-A")
    git(repo, "commit", "-qm", "as it is")
    plain = git(repo, "rev-parse", "HEAD").decode().strip()
    agents = (repo / "src/agents.py").read_text()
    (repo / "src/agents.py").write_text(agents + stand_ins())
    git(repo, "commit", "-qam", "stand-ins")
    scripted = git(repo, "rev-parse", "HEAD").decode().strip()
    # On the first commit: the same stand-ins, from a new file that the patch adds.
    added = "from . import agents\n" + stand_ins().replace("globals()[_name]", "vars(agents)[_name]") + "\n"
    patch = (patch_of("", added, "src/added.py")
             + patch_of(agents, agents + "\nfrom . import added  # noqa\n", "src/agents.py"))
    (repo / "src/agents.py").write_text("raise RuntimeError('the working folder leaked in')\n")
    (repo / "src/leaked.py").write_text("")
    return {"repo": repo, "plain": plain, "scripted": scripted, "patch": patch}


@pytest.fixture(autouse=True)
def offline(monkeypatch, tmp_path):
    """Also for the version's process, which gets this environment: no key works and no address answers."""
    for name in ("AWS_PROFILE", "AWS_REGION", "AWS_DEFAULT_REGION", "MODELLM_BEDROCK_MODEL_ID",
                 "MODELLM_PLOTTING_MODEL_ID", "TEST_HANG", "TEST_TOKENS"):
        monkeypatch.delenv(name, raising=False)
    for name in ("AWS_CONFIG_FILE", "AWS_SHARED_CREDENTIALS_FILE"):
        monkeypatch.setenv(name, str(tmp_path / "none"))
    for name, value in {"AWS_EC2_METADATA_DISABLED": "true", "AWS_ENDPOINT_URL": "http://127.0.0.1:9",
                        "MODELLM_LANGFUSE_ENABLED": "false", "MODELLM_LANGFUSE_PUBLIC": "true",
                        "MODELLM_COST_EXPERIMENTS": "", "TEST_MARKER": str(tmp_path / "marker")}.items():
        monkeypatch.setenv(name, value)


def calls(tmp_path: Path) -> list[dict]:
    path = tmp_path / "marker"
    return [json.loads(line) for line in path.read_text().splitlines()] if path.is_file() else []


def write_setup(tmp_path: Path, text: str, name: str = "other") -> Path:
    setups = tmp_path / "setups"
    setups.mkdir(exist_ok=True)
    (setups / f"{name}.yaml").write_text(text)
    return setups


def command(tmp_path: Path, *words) -> int:
    return main([*words, "--setup", "other"], tmp_path / "scores", tmp_path / "runs", setups=tmp_path / "setups")


def only_run(runs: Path) -> tuple[Path, dict, dict]:
    [path] = runs.glob("2*/result.json")
    return path.parent, json.loads(path.read_text()), json.loads((path.parent / "evaluation.json").read_text())


def test_a_commit_runs_in_its_own_process_and_folder_and_then_in_part(made, tmp_path, monkeypatch, capfd):
    repo, commit = made["repo"], made["scripted"]
    monkeypatch.setattr(code_version, "REPO", repo)
    write_setup(tmp_path, f"code:\n  commit: {commit[:10]}\n")
    before = state_of(repo)

    assert command(tmp_path, "run", NAME) == 0
    dry = capfd.readouterr().out
    assert f"code: commit {commit}, no patch; this version's src/, not today's code" in dry
    assert not (tmp_path / "runs").exists() and not calls(tmp_path)

    context = trace.SpanContext(trace_id=0x1234, span_id=0x56, is_remote=True, trace_flags=trace.TraceFlags(1))
    experiment = {"experiment_id": "e1", "experiment_item_root_observation_id": "r1"}
    with trace.use_span(trace.NonRecordingSpan(context)), _propagate_attributes(experiment=experiment):
        code = command(tmp_path, "run", NAME, "--paid")
    text = capfd.readouterr().out
    folder, record, was = only_run(tmp_path / "runs")
    assert code == 0, record.get("error")
    assert state_of(repo) == before

    seen = calls(tmp_path)
    assert [call["stage"] for call in seen] == ["conceptual modelling", "generating dbt models",
                                                "analytical interpretation", "visualisation generation"]
    for call in seen:  # One other process, only the exported code, private, the same trace and the same cap.
        assert call["pid"] == seen[0]["pid"] != os.getpid()
        assert "factflow-code-" in call["src"] and not call["leaked"]
        assert str(REPO) not in call["path"] and str(repo) not in call["path"]
        assert (call["public"], call["trace"], call["cost"]) == ("false", 0x1234, 0.75)
        # What the SDK puts on each span of an experiment, as it would on a run in today's process.
        assert (call["carried"]["langfuse.experiment.id"], call["carried"]["langfuse.environment"]) == (
            "e1", "sdk-experiment")
    assert not Path(seen[0]["src"]).exists()  # The export is removed.

    assert (was["commit"], was["patch"], was["setup"]["code"]) == (commit, None,
                                                                   {"commit": commit, "patch_sha256": None})
    assert was["evaluation_code"]["commit"] and record["code_version"]["commit"] == commit
    assert "not today's code" in running.experiment_metadata(was)["code"]
    assert main(["open", str(folder)], tmp_path / "scores", tmp_path / "runs") == 0
    shown = capfd.readouterr().out
    assert f"commit {commit}" in shown and "Status: complete" in text and (folder / "page.html").is_file()

    # One agent alone, on the same version, from that run: nothing needs to be allowed.
    assert command(tmp_path, "part", str(folder), "--from", "models", "--to", "results", "--paid") == 0, \
        capfd.readouterr()
    [part] = [path for path in (tmp_path / "runs").glob("2*/result.json") if path.parent != folder]
    part = json.loads(part.read_text())
    assert part["status"] == "complete" and part["part_run"]["marked"] == [] == list(part["part_run"]["allowed"])
    assert part["code_version"]["commit"] == commit and [c["stage"] for c in calls(tmp_path)[4:]] == [
        "analytical interpretation"]
    assert state_of(repo) == before

    # From today's code, the same source was made by other code, and is used only by name.
    write_setup(tmp_path, "{}\n")
    capfd.readouterr()
    assert command(tmp_path, "part", str(folder), "--from", "models") == 1
    assert "--allow other-setup" in capfd.readouterr().err


def test_a_commit_with_a_patch_that_adds_a_file(made, tmp_path, monkeypatch, capfd):
    repo, plain = made["repo"], made["plain"]
    monkeypatch.setattr(code_version, "REPO", repo)
    write_setup(tmp_path, f"code:\n  commit: {plain}\n  patch: stored.patch\n")
    (tmp_path / "setups/stored.patch").write_text(made["patch"])
    before = state_of(repo)

    code = command(tmp_path, "run", NAME, "--paid")
    folder, record, was = only_run(tmp_path / "runs")
    assert code == 0, (record.get("error"), capfd.readouterr())
    assert state_of(repo) == before
    assert calls(tmp_path)[0]["src"].endswith("src/added.py")
    assert (folder / "code.patch").read_text() == made["patch"]
    assert (was["commit"], was["patch"]) == (plain, "code.patch")
    sha = was["setup"]["code"]["patch_sha256"]
    assert sha and sha[:16] in record["code_version"]["lines"]["code"]
    with code_version.exported({"commit": plain}, tmp_path) as version:
        unpatched = version.mark({"sha256": "same", "changes": {}})
    with code_version.exported({"commit": plain, "patch": "stored.patch"}, tmp_path / "setups") as version:
        assert version.mark({"sha256": "same", "changes": {}})["sha256"] != unpatched["sha256"]


def test_the_commit_before_setups_still_runs_a_case(tmp_path, capfd):
    if subprocess.run(["git", "cat-file", "-e", OLD], cwd=REPO, capture_output=True).returncode:
        pytest.skip("This clone doesn't have the older commit")
    agents = git(REPO, "show", f"{OLD}:src/agents.py").decode()
    write_setup(tmp_path, f"code:\n  commit: {OLD}\n  patch: agents.patch\n")
    (tmp_path / "setups/agents.patch").write_text(patch_of(agents, agents + stand_ins(), "src/agents.py"))
    index = (REPO / ".git/index")
    before = index.read_bytes() if index.is_file() else None

    code = command(tmp_path, "run", NAME, "--paid")
    folder, record, was = only_run(tmp_path / "runs")
    assert code == 0, (record.get("error"), capfd.readouterr())
    assert before == (index.read_bytes() if index.is_file() else None)
    assert "setup" not in record and record["code_version"]["commit"] == OLD == was["commit"]
    assert [call["stage"] for call in calls(tmp_path)][-1] == "visualisation generation"
    assert "not today's code" in capfd.readouterr().out and list((tmp_path / "scores").glob("*.json"))


@pytest.mark.parametrize("setup, message", [
    ("code:\n  commit: '0000000000000000000000000000000000000000'\n", "no commit"),
    ("code:\n  commit: 1234567\n", "put quotes around"),
    ("code:\n  commit: not-a-ref\n", "no commit"),
    ("code:\n  commit: HEAD^{tree}\n", "no commit"),
    ("code:\n  patch: absent.patch\n", "no patch file"),
    ("code:\n  commit: HEAD\n  patch: bad.patch\n", "the patch doesn't apply"),
    ("code:\n  branch: main\n", "give `commit`, `patch` or both"),
    ("code:\n", "code has no value"),
    ("code:\n  commit: HEAD\n  patch: old.patch\nagents:\n  analyst: {turn_limit: 9}\n",
     "takes no setup. The setup changes agents"),
    ("code:\n  commit: HEAD\n  patch: broken.patch\n", "SyntaxError"),
])
def test_what_cannot_be_honoured_is_refused_before_anything_is_written(made, tmp_path, monkeypatch, capfd, setup,
                                                                     message):
    repo = made["repo"]
    monkeypatch.setattr(code_version, "REPO", repo)
    monkeypatch.setattr(code_version, "_child", lambda *args: pytest.fail("A run's process was started"))
    write_setup(tmp_path, setup)
    agents = git(repo, "show", "HEAD:src/agents.py").decode()
    workflow = git(repo, "show", "HEAD:src/workflow.py").decode()
    (tmp_path / "setups/bad.patch").write_text(patch_of("never there\n", "changed\n", "src/agents.py"))
    (tmp_path / "setups/broken.patch").write_text(patch_of(agents, agents + "def (\n", "src/agents.py"))
    # As a version from before setups: its run() takes none.
    (tmp_path / "setups/old.patch").write_text(patch_of(
        workflow, workflow.replace("setup: Setup | None = None,", "", 1).replace(
            "setup = setup or current_setup()", "setup = current_setup()"), "src/workflow.py"))
    before = state_of(repo)

    for paid in ([], ["--paid"]):
        assert command(tmp_path, "run", NAME, *paid) == 1
        error = capfd.readouterr().err
        assert message in error, error
    assert not (tmp_path / "runs").exists() and state_of(repo) == before and not calls(tmp_path)


def test_the_cost_cap_holds_and_a_check_acts_in_the_other_process(made, tmp_path, monkeypatch, capfd):
    monkeypatch.setattr(code_version, "REPO", made["repo"])
    write_setup(tmp_path, f"code:\n  commit: {made['scripted']}\n")
    monkeypatch.setenv("TEST_TOKENS", "100000")
    assert command(tmp_path, "run", NAME, "--paid", "--max-cost", "0.01") == 1
    _, record, _ = only_run(tmp_path / "runs")
    assert record["status"] == "failed" and "RunBudgetExceededError" in record["error"]
    # The second agent is reached, and refused its model call.
    assert [e["stage"] for e in record["events"] if e["kind"] == "model_call" and e["detail"].get("model_id")] == [
        "conceptual modelling"]
    assert [call["cost"] for call in calls(tmp_path)] == [0.01, 0.01]

    check = ModuleType("evaluation.evaluators.test_stop")
    check.VERSION, check.QUESTION, check.METHOD = 1, "Stop?", {"sources": {}, "own": "A test."}
    check.evaluate = check.act = lambda run: iter(())
    monkeypatch.setitem(sys.modules, check.__name__, check)
    write_setup(tmp_path, f"code:\n  commit: {made['scripted']}\nchecks:\n  plan: test_stop\n")
    monkeypatch.delenv("TEST_TOKENS")
    shutil.rmtree(tmp_path / "runs")
    assert command(tmp_path, "run", NAME, "--paid") == 0, capfd.readouterr()
    _, record, _ = only_run(tmp_path / "runs")
    assert record["stopped_by_check"]["reason"] == "enough for a test"


def alive(pid: int) -> bool:
    try:
        return Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()[0] != "Z"
    except FileNotFoundError:
        return False


def until(condition, seconds: float = 60):
    end = time.monotonic() + seconds
    while not (found := condition()):
        assert time.monotonic() < end, "Waited too long"
        time.sleep(0.1)
    return found


@pytest.mark.skipif(not Path("/proc/self/stat").is_file(), reason="Needs /proc to see a process")
@pytest.mark.parametrize("sent", [signal.SIGINT, signal.SIGKILL])
def test_the_other_process_is_not_left_running(made, tmp_path, sent):
    write_setup(tmp_path, f"code:\n  commit: {made['scripted']}\n")
    driver = tmp_path / "driver.py"
    driver.write_text(f"""
import signal
from pathlib import Path
from evaluation import code_version
from evaluation.__main__ import main
# As at a terminal: a shell starts a background job with SIGINT ignored, which the tests may be.
signal.signal(signal.SIGINT, signal.default_int_handler)
code_version.REPO = Path({str(made["repo"])!r})
tmp = Path({str(tmp_path)!r})
main(["run", {NAME!r}, "--paid", "--setup", "other"], tmp / "scores", tmp / "runs", setups=tmp / "setups",
     spending=tmp / "spending.json")
""")
    # A killed parent can't remove its export, so it is made where the test's files go.
    env = {**os.environ, "TEST_HANG": "1", "PYTHONPATH": str(REPO), "TMPDIR": str(tmp_path)}
    parent = subprocess.Popen([sys.executable, "-B", str(driver)], cwd=REPO, env=env, start_new_session=True,
                              stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    child = None
    try:
        child = until(lambda: calls(tmp_path))[0]["pid"]
        assert alive(child)
        os.kill(parent.pid, sent)  # Only the parent: a terminal's Ctrl-C would reach both.
        parent.wait(60)
        until(lambda: not alive(child), 30)
        assert len(calls(tmp_path)) == 1  # Not started again.
    finally:
        for pid in (parent.pid, child):
            if pid and alive(pid):
                os.kill(pid, signal.SIGKILL)
        parent.wait(10)
    _, record, was = only_run(tmp_path / "runs")
    assert was["commit"] == made["scripted"]
    if sent == signal.SIGINT:
        assert record["code_version"]["commit"] == made["scripted"]
