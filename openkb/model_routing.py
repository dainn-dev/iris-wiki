"""Translate model IDs at the OpenAI-compatible gateway boundary."""


def litellm_model_id(model: str, *, gateway: bool) -> str:
    """Route a gateway ID through LiteLLM without changing the saved ID.

    A configured OpenAI-compatible gateway owns its model namespaces (for
    example, ``cc/``); they are not LiteLLM provider names.
    """
    if gateway and not model.startswith("openai/"):
        return f"openai/{model}"
    return model
