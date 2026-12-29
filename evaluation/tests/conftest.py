"""No test may pick up the keys of a real Langfuse project from the environment it runs in."""

import pytest

from src import telemetry


@pytest.fixture(autouse=True)
def no_langfuse(monkeypatch):
    for name in ("LANGFUSE_PUBLIC_KEY", "LANGFUSE_SECRET_KEY", "LANGFUSE_BASE_URL", "LANGFUSE_HOST"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("MODELLM_LANGFUSE_ENABLED", "false")
    # The score command sets this, so it is set here and put back afterwards.
    monkeypatch.setenv("MODELLM_LANGFUSE_PUBLIC", "true")
    monkeypatch.setattr(telemetry, "_langfuse_client", None)
    monkeypatch.setattr(telemetry, "_langfuse_public", False)
