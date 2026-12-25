"""The GitHub App delivers GitHub's events: no model or table holds a per-repo webhook (MIP-3872)."""

from django.apps import apps
from django.db import connection
from django.test import TestCase

MODELS = ("GithubWebhookRegistration", "GithubUnregisteredDelivery")


class DroppedGithubTablesTests(TestCase):
    def test_the_models_are_gone(self):
        names = {m.__name__ for m in apps.get_app_config("origin").get_models()}
        self.assertEqual(names & set(MODELS), set())

    def test_the_tables_are_gone(self):
        tables = set(connection.introspection.table_names())
        self.assertEqual(tables & {f"origin_{m.lower()}" for m in MODELS}, set())
