"""Claude and GPT are held back (MIP-2246), so a member's saved choice of either resolves to the
default provider. Tests of the provider machinery (rungs, quota fallback, adapters) lift the hold,
so it stays proven for the day a provider is offered again."""

from unittest import mock

from origin.search_engine.llm import choice


def lift_llm_hold():
    """Class decorator: no provider is held back while a test method runs."""
    return mock.patch.object(choice, "HELD_BACK_PROVIDERS", frozenset())
