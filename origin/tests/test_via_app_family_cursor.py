"""Cursor and Windsurf marks, and an API key's name (MIP-4185)."""

from __future__ import annotations

from types import SimpleNamespace

from django.test import SimpleTestCase

from origin.models.common.api_key_models import ApiKey
from origin.services.mcp_client_family import app_family, counted_family, key_name_family

CURSOR_WEB = "https://www.cursor.com/agents/mcp/oauth/callback"
CURSOR_DESKTOP = "http://localhost:8787/callback"


def client(*uris, name="anything"):
    return SimpleNamespace(client_id="r4nd0m", redirect_uris=" ".join(uris), name=name)


class CursorSignInTests(SimpleTestCase):
    def test_cursor_callbacks_earn_cursor(self):
        self.assertEqual(app_family(client(CURSOR_WEB)), "cursor")
        self.assertEqual(app_family(client(CURSOR_DESKTOP, CURSOR_WEB)), "cursor")

    def test_anything_else_earns_nothing(self):
        for uris in (
            (CURSOR_DESKTOP,),
            (CURSOR_WEB, "https://evil.example/cb"),
            (CURSOR_WEB, "http://localhost:9999/callback"),
            (CURSOR_WEB + "/",),
        ):
            self.assertIsNone(app_family(client(*uris, name="Cursor")), uris)


class KeyNameTests(SimpleTestCase):
    def test_one_app_named_as_a_word(self):
        for name, family in (
            ("Cursor", "cursor"),
            ("Claude scheduled job", "claude"),
            ("my-laptop-claude", "claude"),
            ("chatgpt_2", "chatgpt"),
            ("Windsurf (work)", "windsurf"),
        ):
            self.assertEqual(key_name_family(name), family, name)

    def test_no_app_or_two_apps_is_none(self):
        for name in ("CI bot", "precursor", "claudette", "claude and cursor", "", None):
            self.assertIsNone(key_name_family(name), name)

    def test_the_key_stamps_it_and_the_request_wins(self):
        key = ApiKey(name="Cursor", prefix="gns_x")
        self.assertEqual(key.via()["app"], "cursor")
        key.client_app = "claude"
        self.assertEqual(key.via()["app"], "claude")
        self.assertNotIn("app", ApiKey(name="CI bot", prefix="gns_y").via())

    def test_lists_and_counts_keep_two_families(self):
        self.assertEqual(counted_family("claude"), "claude")
        self.assertIsNone(counted_family("cursor"))
