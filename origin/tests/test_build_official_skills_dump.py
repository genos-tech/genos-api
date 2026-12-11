"""The official-skill build refuses to run without the in-app tool dump (MIP-2448).

Without it the script marked every read-only skill as one that writes (`tool_level: act`) and said
nothing, and skipped its check of the tool names.
"""

from __future__ import annotations

import contextlib
import io
from unittest import mock

from django.test import SimpleTestCase

from origin.tests.test_skills_dashboard_tag import build_script


class ConnectorLinkFieldsTests(SimpleTestCase):
    """`link_md` and `url_md` are fields of the connector's results: the in-app text keeps only the
    chip form the runbook gives beside them."""

    def test_the_ready_link_phrases_become_the_chip_form(self):
        script = build_script()
        chip = "`[#Recap](note:task:<id>)`"
        cases = {
            f"Say the link with the `link_md` the reply holds (without one: {chip}).": (
                f"Say the link with {chip}."
            ),
            f"Say the link: paste the `link_md` the reply holds (without one: {chip}, or "
            "`note:personal:<id>` for a personal note).": (
                f"Say the link: paste {chip}, or `note:personal:<id>` for a personal note."
            ),
            f"Add the `link_md` the reply holds, without one {chip}.": f"Add {chip}.",
            "Never an id: a write's reply has the ready link (`link_md`, `url_md`), so paste that.": (
                "Never an id."
            ),
        }
        for runbook, in_app in cases.items():
            self.assertEqual(script.translate_body("x", runbook, {}), in_app)


class BuildNeedsTheToolDumpTests(SimpleTestCase):
    def test_without_the_dump_nothing_is_built_or_written_and_it_says_why(self):
        script = build_script()
        argv = ["build_official_skills.py", "--docs", "/nowhere", "--release", "v0"]
        err = io.StringIO()
        with (
            mock.patch("sys.argv", argv),
            mock.patch.object(script, "build") as build,
            mock.patch.object(script, "write_outputs") as write_outputs,
            contextlib.redirect_stderr(err),
        ):
            self.assertEqual(script.main(), 2)
        build.assert_not_called()
        write_outputs.assert_not_called()
        self.assertIn("scripts/dump_in_app_tools.py", err.getvalue())
