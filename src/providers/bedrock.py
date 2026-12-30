"""Amazon Bedrock: the app's provider."""

from collections.abc import Mapping

from ..usage import PRICES, REGIONAL_PRICES

name = "bedrock"
# A model ID's prefix, and how a region that can call it begins. global. profiles and bare IDs aren't tied to one.
GEOGRAPHIES = {"us.": ("us-east-", "us-west-"), "au.": ("ap-southeast-2", "ap-southeast-4")}


def check_prices(model_ids: Mapping[str, str | None], region: str) -> None:
    """A named model must be priced where the run calls it, or its cost couldn't be limited or reported."""
    for agent, model in model_ids.items():
        if model and model not in PRICES and (model, region) not in REGIONAL_PRICES:
            raise ValueError(f"{agent}.model has no price in {region}: {model}")


def check_regions(model_ids: Mapping[str, str | None], region: str) -> None:
    """A named model tied to a geography must be callable from where the run calls it."""
    for agent, model in model_ids.items():
        model = model or ""
        for prefix, regions in GEOGRAPHIES.items():
            if model.startswith(prefix) and not region.startswith(regions):
                raise ValueError(f"{agent}.model can't be called from {region}: {model} is a {prefix} profile")


def check(setup, settings) -> None:
    """Only the models that the setup names."""
    check_prices(setup.named_models(), settings.region)
    check_regions(setup.named_models(), settings.region)


def automatic_tool_choice_model(model_class):
    """Adapt the public SDK stream API for models rejecting forced tool choice.

    Preserve SDK structured-output retries/validators and all message/cache blocks.
    Only the transport's tool choice changes, including the SDK's end-turn fallback.
    """
    class AutomaticToolChoiceModel(model_class):
        async def stream(self, *args, tool_choice=None, **kwargs):
            async for event in super().stream(*args, tool_choice={"auto": {}}, **kwargs):
                yield event
    return AutomaticToolChoiceModel


def build(*, model_id: str, region: str, temperature: float | None, max_tokens: int | None,
          read_seconds: int, single_attempt: bool, cache: bool, low_reasoning: bool):
    from botocore.config import Config
    from strands.models import BedrockModel, CacheConfig  # Here, so that a stand-in in its place is used.

    sonnet_55 = "anthropic.claude-sonnet-5-5" in model_id
    model_class = automatic_tool_choice_model(BedrockModel) if sonnet_55 else BedrockModel
    return model_class(
        model_id=model_id,
        **({} if temperature is None else {"temperature": temperature}),
        boto_client_config=Config(read_timeout=read_seconds, connect_timeout=10,
                                  retries={"total_max_attempts": 1} if single_attempt else None),
        region_name=region,
        use_native_token_count=False,
        **({"max_tokens": max_tokens} if max_tokens else {}),
        **({"cache_config": CacheConfig(strategy="auto", tools_ttl=True)} if cache else {}),
        **({"additional_request_fields": {
            "reasoningConfig": {"type": "enabled", "maxReasoningEffort": "low"},
        }} if low_reasoning else {}),
    )
