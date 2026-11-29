"""`python manage.py record_rotation <NAME> <outcome>` — write a secret rotation to the audit trail.

Run by `rotate` (genos-platform tools/rotate, MIP-2687) once per rotation. The command itself does
nothing: `operator_audit` records every command run in production, with its arguments, and that
`ops.command` row is the audit line. Names and an outcome only, checked here, so a value pasted by
mistake is refused. (It would still be in the row's arguments after redaction: never pass one.)
"""

from __future__ import annotations

import re

from django.core.management.base import BaseCommand, CommandError

from origin.management.commands.rotation_check import NAMES

# Rotations that are not one api variable.
OTHER = (
    "COHERE_API_KEY",
    "DATABASE_URL",
    "FLASK_SECRET_KEY",
    "GENOS_API_KEYS",
    "GITHUB_WEBHOOK_SECRET",
    "JWT",
    "OPENSEARCH_APP_PASSWORD",
    "OPENSEARCH_TLS",
    "PLUGIN_REPO_TOKEN",
    "RAILWAY_CLI_LOGIN",
    "REDIS_URL",
    "WARPSTREAM_KEYS",
    "WEBPUSH_VAPID",
)


class Command(BaseCommand):
    help = "Record that a secret was rotated (the audit hook writes the row)."

    def add_arguments(self, parser):
        parser.add_argument("secret", help="The secret's name in SECRETS_INVENTORY.")
        parser.add_argument("outcome", help="done, failed_rolled_back, ...")

    def handle(self, *args, **options):
        if options["secret"] not in (*NAMES, *OTHER):
            raise CommandError("not the name of a secret")
        if not re.fullmatch(r"[a-z0-9_]{1,40}", options["outcome"]):
            raise CommandError("outcome: lowercase words joined by _")
        self.stdout.write(f"recorded: {options['secret']} {options['outcome']}")
