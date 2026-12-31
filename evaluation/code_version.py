"""Run another version of the product's code: a commit, with or without a stored patch.

The version is exported to a temporary folder, without touching the working folder or anything in Git. Its src/ runs
in a process of its own: this file, run as a script. Only the run happens there. The setup's record, the experiment,
the scores and the report are today's, and the version's evaluation/ is never run.

The imports at the top are all from the standard library: the script must not import today's src/.
"""

import _thread
import hashlib
import importlib.util
import json
import os
import subprocess
import sys
import tarfile
import tempfile
import threading
import time
from contextlib import contextmanager, suppress
from dataclasses import dataclass, fields, replace
from io import BytesIO
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
# What enforces the limits, the SQL rules and privacy. A version's own run, so the difference is said.
GUARDS = tuple(f"src/{name}.py" for name in
               ("config", "execution", "usage", "sql_policy", "database", "dbt", "workspace", "telemetry"))
PROBE_SECONDS = 120
SPARE_SECONDS = 600  # Beyond the run's own time limit, after which its process is killed.
STOP_SECONDS = 15  # For the process to end once it has been told to.
LEAVE_SECONDS = 5  # For the process to unwind once its parent is gone.
# Files that a run's process keeps open too: a series' lock, which then holds until that process has ended.
HELD: set[int] = set()


@dataclass(frozen=True)
class Version:
    commit: str
    folder: Path  # The exported code.
    patch: bytes | None
    lines: dict  # What the dry run, the metadata and `open` say, by name.

    @property
    def own_dbt_model(self) -> bool:
        """Whether this version has a dbt_model_id. One from before it runs the dbt engineer on model_id."""
        config = self.folder / "src/config.py"
        return config.is_file() and "dbt_model_id" in config.read_text(encoding="utf-8")

    def settings(self, settings):
        """The settings as this version uses them, which its setup's record must be made with."""
        return settings if self.own_dbt_model else replace(settings, dbt_model_id=settings.model_id)

    def mark(self, used: dict) -> dict:
        """The setup's record with the version in it, and in its fingerprint."""
        code = {"commit": self.commit, "patch_sha256": self.patch and hashlib.sha256(self.patch).hexdigest()}
        identity = json.dumps([used["sha256"], code], sort_keys=True).encode()
        return {**used, "code": code, "sha256": hashlib.sha256(identity).hexdigest()[:16],
                "changes": {**used["changes"], **self.lines}}

    def check(self, settings, used: dict, *, case: dict | None, contract: int | None = None) -> None:
        """Refuse, before anything is written or spent, what this version can't honour. `contract` is for a
        part-run: today's, which what is handed over is written in."""
        job = self._job(settings, used, case=case, contract=contract)
        done = subprocess.run(_command(), input=_line({**job, "probe": True}), cwd=self.folder,
                              env=_environment(self), capture_output=True, timeout=PROBE_SECONDS)
        try:
            problem = json.loads(done.stdout.splitlines()[-1])["problem"]
        except (IndexError, ValueError, KeyError):
            problem = f"it can't be tried: {done.stderr.decode(errors='replace').strip()[-500:]}"
        if problem:
            raise ValueError(f"Can't run commit {self.commit[:12]}{' with the patch' if self.patch else ''}: "
                             f"{problem}")

    def run(self, settings, used: dict, workspace, request: str, *, files=(), case: dict | None = None,
            part=None) -> dict:
        """Run the chain in the version's own process and return the run's record."""
        from langfuse._client.propagation import _get_propagated_context_key, propagated_keys
        from opentelemetry import context, propagate
        from src.workspace import atomic_json  # Today's: this runs in today's process.

        trace: dict = {}
        propagate.inject(trace)  # The run's trace goes on from the experiment's item.
        # The experiment's attributes, and by them its environment, which the SDK carries to each later span in
        # this process only, in context values that the trace context above doesn't hold.
        names = map(_get_propagated_context_key, sorted(propagated_keys))
        carried = {name: value for name in names if (value := context.get_value(name)) is not None}
        job = self._job(settings, used, case=case, contract=None)
        job |= {"runs": str(workspace.root), "run_id": workspace.run_id, "request": request, "trace": trace,
                "carried": carried,
                "files": [str(Path(path).resolve()) for path in files]}
        if part:
            accepted = part.accepted and [[spec.model_dump(mode="json"), result.model_dump(mode="json")]
                                          for spec, result in part.accepted]
            job["part"] = {"start": part.start, "stop": part.stop, "record": part.record, "about": part.about,
                           "accepted": accepted}
        code, state = None, None
        started, limit = time.monotonic(), settings.run_seconds + SPARE_SECONDS
        try:
            code = _child(job, self, limit)
        finally:
            # Also after Ctrl-C: whatever record there is says which version made it.
            path = workspace.result_path
            if path.is_file() or code is not None:
                state = (json.loads(path.read_text(encoding="utf-8")) if path.is_file()
                         else {"run_id": workspace.run_id, "request": request, "events": []})
                if code is not None and state.get("status") not in ("complete", "failed"):
                    state |= {"status": "failed", "error": "The process running the other version ended early "
                                                           f"(exit code {code})"}
                    if time.monotonic() - started < limit:  # Not stopped by us for running too long.
                        state["process_ended_early"] = True
                state["code_version"] = {**used["code"], "lines": self.lines}
                atomic_json(path, state)
        return state

    def _job(self, settings, used: dict, *, case, contract) -> dict:
        given = {name: value for name, value in used["changes"].items() if name not in self.lines}
        names = ("region", "model_id", "plotting_model_id", "runs_root", "max_cost_usd", "run_seconds",
                 "max_model_calls", "max_output_tokens", "max_analyses", "max_charts", "max_file_bytes",
                 "max_upload_bytes", "max_prompt_chars", "max_source_rows", "max_source_columns",
                 "max_profile_chars", "retention_seconds", "workspace_bytes",
                 *(["dbt_model_id"] if self.own_dbt_model else []))
        return {"folder": str(self.folder), "settings": {name: getattr(settings, name) for name in names},
                "setup": given, "checks": bool(given.get("checks")), "case": case, "contract": contract}


@contextmanager
def exported(spec: dict | None, beside: Path):
    """The version a setup's `code` names, or None without one. The folder is removed afterwards. A patch's path
    is relative to `beside`, the setups' folder."""
    if spec is None:
        yield None
        return

    def refuse(problem: str):
        raise ValueError(f"Setup's code: {problem}")

    if not (isinstance(spec, dict) and spec and set(spec) <= {"commit", "patch"}
            and all(isinstance(value, str) and value.strip() for value in spec.values())):
        refuse("give `commit`, `patch` or both, each as text; put quotes around a commit that is all digits")
    patch = None
    if "patch" in spec:
        path = Path(beside) / spec["patch"]
        if not path.is_file():
            refuse(f"no patch file {path}")
        patch = path.read_bytes()  # Read once: these bytes are applied, fingerprinted and kept with the run.
    asked = spec.get("commit", "HEAD")
    env = {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}
    env["GIT_OPTIONAL_LOCKS"] = "0"

    def git(*args, cwd=REPO, **more) -> subprocess.CompletedProcess:
        return subprocess.run(["git", *args], cwd=cwd, capture_output=True, **{"env": env, **more})

    found = git("rev-parse", "--verify", "--quiet", "--end-of-options", f"{asked}^{{commit}}")
    if found.returncode:
        refuse(f"no commit '{asked}' in this repository")
    commit = found.stdout.decode().strip()
    with tempfile.TemporaryDirectory(prefix="factflow-code-") as temporary:
        folder = Path(temporary).resolve() / "code"
        archive = git("archive", "--format=tar", commit)
        if archive.returncode:
            refuse(f"commit {commit[:12]} can't be exported: {archive.stderr.decode(errors='replace').strip()}")
        with tarfile.open(fileobj=BytesIO(archive.stdout)) as tar:
            tar.extractall(folder, filter="data")
        if patch is not None:
            # The ceiling stops Git from finding a repository: inside one, `apply` can skip files and succeed.
            done = git("-c", "apply.ignoreWhitespace=no", "apply", "--whitespace=nowarn", "-", cwd=folder,
                       input=patch, env={**env, "GIT_CEILING_DIRECTORIES": temporary})
            if done.returncode:
                refuse(f"the patch doesn't apply to commit {commit[:12]}: "
                       f"{done.stderr.decode(errors='replace').strip()[:500]}")
        # A link could lead back into the working folder.
        if any(path.is_symlink() for path in folder.rglob("*")):
            refuse("the version holds a symbolic link")
        # Without this file, Python would take today's src/ instead of this one.
        if not (folder / "src" / "__init__.py").is_file():
            refuse(f"commit {commit[:12]} has no src/__init__.py")

        def differs(name: str) -> bool:
            theirs, ours = folder / name, REPO / name
            return (theirs.read_bytes() if theirs.is_file() else None) != (ours.read_bytes() if ours.is_file()
                                                                           else None)

        patched = f"patch sha256 {hashlib.sha256(patch).hexdigest()[:16]}" if patch else "no patch"
        lines = {"code": f"commit {commit}, {patched}; this version's src/, not today's code"}
        if differs("uv.lock"):
            lines["code.packages"] = "its uv.lock differs; today's installed packages are used"
        if guards := [name for name in GUARDS if differs(name)]:
            lines["code.guards"] = "differ from today's: " + ", ".join(Path(name).stem for name in guards)
        yield Version(commit, folder, patch, lines)


def _command() -> list[str]:
    # -I: neither the working folder nor PYTHONPATH is searched for code.
    return [sys.executable, "-I", "-B", str(Path(__file__).resolve())]


def _environment(version: Version) -> dict:
    env = {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}
    env.pop("MODELLM_COST_EXPERIMENTS", None)
    return {**env, "GIT_CEILING_DIRECTORIES": str(version.folder.parent), "MODELLM_GIT_SHA": version.commit}


def _line(job: dict) -> bytes:
    return json.dumps(job, default=str).encode() + b"\n"


def _child(job: dict, version: Version, seconds: float) -> int:
    """Start the run's process and wait for it. It is never left running.

    Its input pipe stays open while this process wants it: when it closes, also because this process was killed,
    the other one stops.
    """
    process = subprocess.Popen(_command(), cwd=version.folder, env=_environment(version), stdin=subprocess.PIPE,
                               pass_fds=tuple(HELD))
    try:
        process.stdin.write(_line(job))
        process.stdin.flush()
        with suppress(subprocess.TimeoutExpired):
            process.wait(seconds)
    finally:
        try:
            with suppress(OSError):
                process.stdin.close()
            with suppress(subprocess.TimeoutExpired):
                process.wait(STOP_SECONDS)
        finally:
            if process.poll() is None:
                process.kill()
                process.wait()
    return process.returncode


# What follows runs in the version's own process.

def _ready(job: dict) -> dict:
    """Import the version's code and build what its `run` takes. Raises if it can't honour what is asked."""
    import inspect

    from src import telemetry, workflow
    from src.config import ReleaseSettings
    from src.workspace import RunWorkspace  # noqa: F401  It must be there.

    needed = ["on_event", "workspace", "settings", *(["setup"] if job["setup"] else []),
              *(["part"] if job["contract"] or "part" in job else []), *(["checks"] if job["checks"] else [])]
    if absent := [name for name in needed if name not in inspect.signature(workflow.run).parameters]:
        asked = f" The setup changes {', '.join(job['setup'])}." if "setup" in absent else ""
        raise ValueError(f"its run() in src/workflow.py takes no {', '.join(absent)}.{asked}")
    if absent := sorted(set(job["settings"]) - {field.name for field in fields(ReleaseSettings)}):
        raise ValueError(f"its settings have no {', '.join(absent)}, so those limits couldn't be set")
    # The cost cap and the private trace.
    if absent := [name for module, name in ((workflow, "use_budget"), (telemetry, "configure_langfuse"),
                                            (telemetry, "_langfuse_public"), (telemetry, "flush_telemetry"))
                  if not hasattr(module, name)]:
        raise ValueError(f"it has no {', '.join(absent)}, so the cost limit or privacy couldn't be held")
    settings = ReleaseSettings(**job["settings"])
    settings.validate()
    ready = {"settings": settings}
    if job["contract"]:
        from src.core.contracts import CONTRACT_VERSION
        if CONTRACT_VERSION != job["contract"]:
            raise ValueError(f"it has contract {CONTRACT_VERSION}, and what is handed over is contract "
                             f"{job['contract']}")
    tools = [reference for agent in (job["setup"].get("agents") or {}).values()
             for reference in (agent.get("replace_tools") or {}).values()]
    if job["checks"] or any(reference.startswith("evaluation.") for reference in tools):
        # Checks and tools kept with the evaluation are its code, so today's, loaded without opening the working
        # folder to other imports.
        today = REPO / "evaluation"
        spec = importlib.util.spec_from_file_location("evaluation", today / "__init__.py",
                                                      submodule_search_locations=[str(today)])
        sys.modules["evaluation"] = module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
    if job["setup"]:
        from src.setup import Setup
        setup = ready["setup"] = Setup.from_data(job["setup"])
        setup.check_prices(settings.region)
        setup.check_regions(settings.region)
    if job["checks"]:
        from evaluation.setup_file import acting_checks
        ready["checks"] = acting_checks(ready["setup"], job["case"])
    folder = Path(job["folder"])
    for name, module in list(sys.modules.items()):
        if name == "src" or name.startswith("src."):
            for found in list(getattr(module, "__path__", [])) or [module.__file__]:
                if not Path(found).resolve().is_relative_to(folder):
                    raise ValueError(f"{name} would come from {found}, not from the version")
    return ready


def _main() -> None:
    received = b""
    while not received.endswith(b"\n"):
        chunk = os.read(0, 65536)
        if not chunk:
            sys.exit("No job was given")
        received += chunk
    job = json.loads(received)
    # The version first, and never the working folder, which the installed project would otherwise add.
    sys.path[:] = [job["folder"], *(path for path in sys.path if Path(path).resolve() != REPO)]
    if job.get("probe"):
        try:
            _ready(job)
            problem = None
        except Exception as error:
            problem = f"{error}" if isinstance(error, ValueError) else f"{type(error).__name__}: {error}"
        print(json.dumps({"problem": problem}))
        return

    def parent_gone():
        while os.read(0, 4096):
            pass
        _thread.interrupt_main()
        time.sleep(LEAVE_SECONDS)
        os._exit(1)

    threading.Thread(target=parent_gone, daemon=True).start()
    ready = _ready(job)

    from opentelemetry import context, propagate
    from src import telemetry, workflow
    from src.workspace import RunWorkspace

    telemetry.configure_langfuse()
    telemetry._langfuse_public = False
    carried = propagate.extract(job["trace"])
    for name, value in job["carried"].items():
        carried = context.set_value(name, value, carried)
    context.attach(carried)
    if part := job.get("part"):
        from src.core.contracts import AcceptedAnalysisResult, AnalysisSpec
        accepted = part.pop("accepted")
        ready["part"] = workflow.PartOfChain(**part, accepted=accepted and [
            (AnalysisSpec.model_validate(spec), AcceptedAnalysisResult.model_validate(result))
            for spec, result in accepted])
    started = time.monotonic()

    def on_event(event: dict) -> None:
        if event["kind"] == "start":
            with suppress(OSError):
                print(f"  {time.monotonic() - started:>5.0f}s  {event['stage']}", flush=True)

    runs = Path(job["runs"])
    try:
        workflow.run([Path(path) for path in job["files"]], job["request"], runs,
                     workspace=RunWorkspace(runs, job["run_id"]), on_event=on_event, **ready)
    finally:
        telemetry.flush_telemetry()


if __name__ == "__main__":
    _main()
