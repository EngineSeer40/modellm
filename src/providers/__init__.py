"""Who answers the agents' model calls. A setup names a provider; without one it is Bedrock.

Each provider is a module here that has what ``Provider`` lists, imported only when it is asked for.
"""

import importlib
from typing import TYPE_CHECKING, Protocol

if TYPE_CHECKING:
    from strands.models import Model

    from ..config import ReleaseSettings
    from ..setup import Setup

DEFAULT_PROVIDER = "bedrock"
SIMULATED_PROVIDER = "claude_code"  # Claude Code answers in place of Bedrock.
PROVIDERS = (DEFAULT_PROVIDER, SIMULATED_PROVIDER)


class Provider(Protocol):
    name: str

    def check(self, setup: "Setup", settings: "ReleaseSettings") -> None:
        """Refuse, before the run starts, what can't be called."""

    def build(self, *, model_id: str, region: str, temperature: float | None, max_tokens: int | None,
              read_seconds: int, single_attempt: bool, cache: bool, low_reasoning: bool) -> "Model":
        """The model for one agent's call. Its ``client.meta.region_name`` goes into the call's record.

        A None temperature or max_tokens leaves the model's own. A model may hold ``call_record``, a small
        mapping that goes into the call's record, with what it says it used under ``usage``.
        """


def get_provider(name: str | None = None) -> Provider:
    name = DEFAULT_PROVIDER if name is None else name
    if name not in PROVIDERS:
        raise ValueError(f"Unknown provider: {name!r}. The providers are {', '.join(PROVIDERS)}")
    return importlib.import_module(f".{name}", __name__)
