"""`.railway/railway.ts` holds names and references, never a value (MIP-3450). This repo is public."""

import re
from pathlib import Path

from django.test import SimpleTestCase

from origin.tests.railway_ts import env_values, service_names

RAILWAY_TS = Path(__file__).resolve().parents[2] / ".railway" / "railway.ts"
_REFERENCE = re.compile(r'"\$\{\{(?:[\w -]+\.)?[A-Za-z_]\w*\}\}"')
# Text next to a reference, reviewed as public. Never a secret.
_MIXED = {("reminder-tick", "ALLOWED_HOSTS"): '"api.genosai.dev,${{RAILWAY_PUBLIC_DOMAIN}}"'}


def _written_values(source: str) -> list[str]:
    """`service: NAME` of each variable that is neither preserve() nor exactly one reference."""
    return [
        f"{service}: {name}"
        for service in service_names(source)
        for name, value in env_values(source, service).items()
        if value != "preserve()"
        and not _REFERENCE.fullmatch(value)
        and _MIXED.get((service, name)) != value
    ]


class RailwayEnvValuesTests(SimpleTestCase):
    def setUp(self):
        self.source = RAILWAY_TS.read_text()

    def test_no_value_is_written_in_the_file(self):
        self.assertEqual(_written_values(self.source), [], "use preserve() or one reference")

    def test_a_value_would_be_found(self):
        for text in ('"hunter2"', '"postgres://u:pw@${{Postgres.PGHOST}}"'):
            source = f'const a = service("a", {{ env: {{ DATABASE_URL: {text} }} }});'
            self.assertEqual(_written_values(source), ["a: DATABASE_URL"])

    def test_a_reference_counts_and_hides_nothing_after_it(self):
        source = """const a = service("a", { env: {
            // a comment with a } and OLD_NAME: "x"
            DATABASE_URL: "${{Postgres.DATABASE_URL}}",
            DJANGO_DEBUG: preserve(),
        } });"""
        self.assertEqual(
            env_values(source, "a"),
            {"DATABASE_URL": '"${{Postgres.DATABASE_URL}}"', "DJANGO_DEBUG": "preserve()"},
        )

    def test_every_variable_in_the_file_is_read(self):
        lines = re.findall(r"^      [A-Z][A-Z0-9_]*: ", self.source, re.M)
        read = [n for s in service_names(self.source) for n in env_values(self.source, s)]
        self.assertGreater(len(read), 300)
        self.assertEqual(len(read), len(lines))

    def test_every_service_that_runs_this_code_keeps_the_report_and_block_switch(self):
        # MIP-3634: a job that sends mail or notifications leaves out what a block hides only where
        # the switch is on, and an apply deletes a variable the file does not declare.
        missing = [
            name
            for name in service_names(self.source)
            if "REPORT_AND_BLOCK_ENABLED" not in env_values(self.source, name)
        ]
        # The first runs genos-collab's code; the second only calls backend-django.
        self.assertEqual(missing, ["collab-orphan-sweep", "file-purge"])
