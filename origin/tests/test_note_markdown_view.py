"""`POST /api/v3/notes/markdown/` (MIP-4188): a pure conversion, signed in only."""

from unittest.mock import patch

from django.test import SimpleTestCase, override_settings
from rest_framework.test import APIRequestFactory, force_authenticate

from origin.models.common.user_models import CustomUser
from origin.views.note.note_markdown_views import NoteMarkdownThrottle, NoteMarkdownView

URL = "/api/v3/notes/markdown/"


class NoteMarkdownViewTests(SimpleTestCase):
    def post(self, body, user=True):
        request = APIRequestFactory().post(URL, body, format="json")
        if user:
            force_authenticate(request, user=CustomUser(id="00000000-0000-0000-0000-000000000001"))
        with patch.object(NoteMarkdownThrottle, "allow_request", return_value=True):
            return NoteMarkdownView.as_view()(request)

    def test_signed_out_is_refused(self):
        self.assertEqual(self.post({"markdown": "a"}, user=False).status_code, 401)

    def test_markdown_becomes_blocks(self):
        answer = self.post({"markdown": "\ufeff# Title\r\n\r\n- one\r\n- [ ] two"})
        self.assertEqual(answer.status_code, 200)
        self.assertEqual(
            [block["type"] for block in answer.data["blocks"]],
            ["heading", "bulletListItem", "checkListItem"],
        )

    def test_mentions_stay_text(self):
        blocks = self.post({"markdown": "Hello [@Ken](user:abc)"}).data["blocks"]
        self.assertNotIn("mention", [item["type"] for item in blocks[0]["content"]])

    def test_blocks_become_markdown(self):
        blocks = self.post({"markdown": "# Title\n\ntext"}).data["blocks"]
        self.assertEqual(self.post({"blocks": blocks}).data["markdown"], "# Title\n\ntext")

    @override_settings(AGENT_MAX_BODY_BYTES=10)
    def test_too_large_text(self):
        self.assertEqual(self.post({"markdown": "あ" * 4}).status_code, 413)

    def test_too_large_blocks(self):
        with patch("origin.views.note.note_markdown_views.MAX_BLOCKS_BYTES", 10):
            self.assertEqual(self.post({"blocks": [{"type": "paragraph"}]}).status_code, 413)

    def test_a_table_that_would_be_written_out_huge_is_refused(self):
        rows = [{"cells": [[]] * 2000}] + [{"cells": []}] * 2000
        table = {"type": "table", "content": {"type": "tableContent", "rows": rows}}
        nested = {"type": "paragraph", "content": [], "children": [table]}
        self.assertEqual(self.post({"blocks": [nested]}).status_code, 413)

    def test_an_ordinary_table_is_written_out(self):
        blocks = self.post({"markdown": "| a | b |\n| - | - |\n| 1 | 2 |"}).data["blocks"]
        self.assertIn("| 1 | 2 |", self.post({"blocks": blocks}).data["markdown"])

    def test_neither_or_both_is_refused(self):
        for body in ({}, {"markdown": 1}, {"markdown": "a", "blocks": []}, []):
            self.assertEqual(self.post(body).status_code, 400, body)
