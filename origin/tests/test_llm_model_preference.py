"""Tests for `PATCH /api/v2/user/preferences/llm-model/`.

The Settings model picker is fed by `MODEL_CATALOG` (via
`/api/v2/agent/models/`), but SAVING a choice goes through a separate
hard-coded provider allowlist in `LlmModelPreferenceView.patch`. Those
two lists are maintained by hand and nothing else in the suite ties them
together — a provider present in the catalog but missing from the
allowlist renders a selectable model whose save 400s, and every other
test still passes. That is exactly what happened when the OpenAI rungs
were added, hence this file.

Claude and GPT are held back (MIP-2246), so the save refuses them; the round-trip tests lift the
hold to keep proving the allowlists agree for the day a provider is offered again.
"""

from unittest import mock

from django.conf import settings
from django.contrib.auth import get_user_model
from django.test import TestCase, override_settings
from rest_framework.test import APIClient

from origin.search_engine.llm import choice as llm_choice
from origin.search_engine.llm.choice import resolve_user_choice, resolve_user_effort

User = get_user_model()

URL = "/api/v2/user/preferences/llm-model/"


def _gemini_server():
    return override_settings(SEARCH_ENGINE={**settings.SEARCH_ENGINE, "LLM_PROVIDER": "gemini"})


class _Base(TestCase):
    def setUp(self):
        self.client = APIClient()
        self.user = User.objects.create_user(
            username="llm-pref-user",
            email="llm-pref@test.com",
            password="testpass123",
            is_email_verified=True,
        )
        self.client.force_authenticate(user=self.user)


class TestLlmModelPreference(_Base):
    """The save and resolve allowlists, with no provider held back."""

    def setUp(self):
        super().setUp()
        patcher = mock.patch.object(llm_choice, "HELD_BACK_PROVIDERS", frozenset())
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_every_catalog_provider_can_be_saved(self):
        """The save allowlist must cover every provider in MODEL_CATALOG.

        Iterates the shipped catalog rather than a hard-coded list, so a
        future provider is covered the day its rungs are added.
        """
        catalog = settings.SEARCH_ENGINE["MODEL_CATALOG"]
        self.assertTrue(catalog, "MODEL_CATALOG is empty")
        seen = set()
        for entry in catalog:
            provider, model = entry["provider"], entry["model"]
            resp = self.client.patch(
                URL, {"provider": provider, "model": model}, format="json"
            )
            self.assertEqual(
                resp.status_code,
                200,
                f"saving catalog entry ({provider}, {model}) failed with "
                f"{resp.status_code}: {resp.content!r} — the picker offers this "
                f"model but the save allowlist rejects its provider",
            )
            self.user.refresh_from_db()
            self.assertEqual(self.user.preferred_llm_provider, provider)
            self.assertEqual(self.user.preferred_llm_model, model)
            seen.add(provider)
        # Guards against the catalog silently losing a provider entirely.
        self.assertEqual(seen, {"gemini", "claude", "openai"})

    def test_saved_openai_choice_round_trips_through_the_resolver(self):
        """Saving is only half the path — the resolver must accept it too.

        `resolve_user_choice` has its own allowlist; if it disagreed with
        the save path, the preference would persist and then be silently
        ignored at ask time.
        """
        self.client.patch(
            URL, {"provider": "openai", "model": "gpt-5.6-terra"}, format="json"
        )
        self.user.refresh_from_db()
        choice = resolve_user_choice(
            self.user.preferred_llm_provider, self.user.preferred_llm_model
        )
        self.assertEqual(choice.provider, "openai")
        self.assertEqual(choice.model, "gpt-5.6-terra")

    def test_unknown_provider_is_rejected(self):
        resp = self.client.patch(
            URL, {"provider": "mistral", "model": "mistral-large"}, format="json"
        )
        self.assertEqual(resp.status_code, 400)

    def test_empty_provider_clears_the_preference(self):
        self.client.patch(URL, {"provider": "openai", "model": "gpt-5.6-sol"}, format="json")
        resp = self.client.patch(URL, {"provider": "", "model": ""}, format="json")
        self.assertEqual(resp.status_code, 200)
        self.user.refresh_from_db()
        self.assertEqual(self.user.preferred_llm_provider, "")


class TestHeldBackProviders(_Base):
    """Claude and GPT cannot be chosen while Genos does not offer them (MIP-2246)."""

    def setUp(self):
        super().setUp()
        override = _gemini_server()
        override.enable()
        self.addCleanup(override.disable)

    def test_saving_claude_or_openai_is_refused_and_nothing_is_stored(self):
        for body in (
            {"provider": "claude", "model": "claude-sonnet-5-5"},
            {"provider": " OpenAI ", "model": ""},
            {"provider": "claude", "effort": "high"},
        ):
            resp = self.client.patch(URL, body, format="json")
            self.assertEqual(resp.status_code, 400, body)
        self.user.refresh_from_db()
        self.assertEqual(self.user.preferred_llm_provider, "")
        self.assertEqual(self.user.preferred_llm_model, "")
        self.assertEqual(self.user.preferred_llm_effort, "")

    def test_gemini_and_empty_are_still_accepted(self):
        for provider in ("gemini", ""):
            resp = self.client.patch(URL, {"provider": provider, "effort": "high"}, format="json")
            self.assertEqual(resp.status_code, 200, provider)

    def test_a_choice_saved_earlier_resolves_to_the_default_and_stays_stored(self):
        self.user.preferred_llm_provider = "claude"
        self.user.preferred_llm_model = "claude-opus-5-5"
        self.user.save()

        legacy = resolve_user_choice("claude", "claude-opus-5-5")
        self.assertEqual((legacy.provider, legacy.model), ("gemini", settings.SEARCH_ENGINE["GEMINI_MODEL"]))

        # On effort levels the member keeps the rung their saved model stood for.
        effort = resolve_user_effort("claude", "", "claude-opus-5-5")
        self.assertEqual((effort.provider, effort.effort), ("gemini", "high"))
        self.assertEqual(effort.model, settings.LLM_CATALOG.model_for_effort("gemini", "high"))

        self.user.refresh_from_db()
        self.assertEqual(self.user.preferred_llm_model, "claude-opus-5-5")

    def test_the_models_endpoint_shows_the_default_as_current(self):
        self.user.preferred_llm_provider = "openai"
        self.user.save()
        data = self.client.get("/api/v2/agent/models/").json()
        self.assertEqual(data["current"]["provider"], "gemini")
        # The catalog still lists the held-back providers, so the picker can grey them out.
        self.assertIn("openai", {m["provider"] for m in data["models"]})

    def test_the_servers_own_provider_is_not_held_back(self):
        with override_settings(SEARCH_ENGINE={**settings.SEARCH_ENGINE, "LLM_PROVIDER": "claude"}):
            resp = self.client.patch(URL, {"provider": "claude", "effort": "low"}, format="json")
            self.assertEqual(resp.status_code, 200)
            self.assertEqual(resolve_user_effort("claude", "low", "").provider, "claude")
            self.assertEqual(
                self.client.patch(URL, {"provider": "openai"}, format="json").status_code, 400
            )
