"""The email card must shrink on a phone: no fixed pixel width outside the Outlook-only wrapper (MIP-2988)."""

import re
from pathlib import Path

from django.test import SimpleTestCase

TEMPLATES = Path(__file__).resolve().parent.parent / "templates" / "emails"
OUTLOOK_ONLY = re.compile(r"<!--\[if mso\]>.*?<!\[endif\]-->", re.S)
TABLE = re.compile(r"<table\b[^>]*>")


class EmailCardWidthTests(SimpleTestCase):
    def test_a_table_capped_at_480px_is_fluid(self):
        cards = {}
        for path in sorted(TEMPLATES.rglob("*.html")):
            html = OUTLOOK_ONLY.sub("", path.read_text(encoding="utf-8"))
            for tag in TABLE.findall(html):
                if re.search(r"max-width:\s*480px", tag):
                    cards.setdefault(path.name, []).append(tag)

        self.assertIn("password_reset.html", cards)
        for name, tags in cards.items():
            for tag in tags:
                with self.subTest(template=name):
                    self.assertRegex(tag, r"(?<![-\w])width:\s*100%")

    def test_outlook_gets_the_480px_wrapper_opened_and_closed(self):
        for path in sorted(TEMPLATES.glob("*.html")):
            html = path.read_text(encoding="utf-8")
            with self.subTest(template=path.name):
                self.assertEqual(
                    html.count("<!--[if mso]><table"),
                    html.count("<!--[if mso]></td></tr></table><![endif]-->"),
                )
