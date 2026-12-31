"""No test may pick up the keys of a real Langfuse project from the environment it runs in."""

import os

import pytest

from evaluation import __main__, scoring, spending
from src import telemetry


def pytest_configure(config):
    config.addinivalue_line("markers", "when(reason): worth running only when this happens. Left out unless "
                                       "-m when is given or the test is named with ::")


def pytest_collection_modifyitems(config, items):
    if "when" in config.option.markexpr:
        return
    named = {arg.split("::")[-1].split("[")[0] for arg in config.args if "::" in arg}
    left = [item for item in items if item.get_closest_marker("when") and item.originalname not in named]
    if left:
        config.hook.pytest_deselected(items=left)
        items[:] = [item for item in items if item not in left]


@pytest.fixture(scope="session", autouse=True)
def no_real_total(tmp_path_factory):
    """No test reads or writes the running total of real spending. For the session, so that fixtures wider than
    one test, which run commands too, are covered. A test that runs a command in another process has to give it
    the place itself, so a change to the real file fails the session."""

    def real():
        return spending.SPENDING.read_bytes() if spending.SPENDING.exists() else None

    before = real()
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(__main__, "SPENDING", tmp_path_factory.mktemp("spending") / "spending.json")
        yield
    assert real() == before, f"A test wrote to the real running total, {spending.SPENDING}"


@pytest.fixture(autouse=True)
def no_langfuse(monkeypatch):
    for name in ("LANGFUSE_PUBLIC_KEY", "LANGFUSE_SECRET_KEY", "LANGFUSE_BASE_URL", "LANGFUSE_HOST"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("MODELLM_LANGFUSE_ENABLED", "false")
    # The score command sets this, so it is set here and put back afterwards.
    monkeypatch.setenv("MODELLM_LANGFUSE_PUBLIC", "true")
    monkeypatch.setattr(telemetry, "_langfuse_client", None)
    monkeypatch.setattr(telemetry, "_langfuse_public", False)


@pytest.fixture
def no_claude(tmp_path, monkeypatch):
    """A `claude` that only fails, ahead of any real one: a simulated run can be asked for, and nothing called."""
    folder = tmp_path / "bin"
    folder.mkdir()
    (folder / "claude").write_text("#!/bin/sh\nexit 1\n")
    (folder / "claude").chmod(0o755)
    monkeypatch.setenv("PATH", f"{folder}{os.pathsep}{os.environ['PATH']}")


@pytest.fixture
def without_accuracy(monkeypatch):
    """The attached evaluators less `accuracy`, for tests of how scores are stored and sent that count them."""
    real = scoring.load_evaluators
    monkeypatch.setattr(scoring, "load_evaluators",
                        lambda *args, **kwargs: [one for one in real(*args, **kwargs) if one[1] != "accuracy"])
