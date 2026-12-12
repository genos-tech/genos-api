"""`get_note` reads a long HTML note's page in parts (`html_offset`, behind `MCP_RESULT_LIMITS`).

A page can be 512 KB, far more than one answer holds. An answer that fits is the one it always was;
otherwise the page comes in parts that join back into exactly the saved page, and nothing ever says
there is no more while part of it is still unread.
"""

from __future__ import annotations

import json
import os
from unittest import mock

from django.test import override_settings

from origin.views.public.mcp import result_limits as rl
from origin.views.public.mcp import tools

from .test_mcp_save_html_note import GOOD, HtmlBase


def on():
    return mock.patch.dict(os.environ, {rl.FLAG_ENV: "1"})


def long_page(rows: int) -> str:
    """A page of about 120 bytes per row, with the quotes and newlines JSON makes longer."""
    lines = "".join(
        f'<p class="row" data-n="{i}">Row {i:04d}: velocity "dropped" \\ again {"x" * 60}</p>\n'
        for i in range(rows)
    )
    return GOOD.replace("</body>", f"{lines}</body>")


class Base(HtmlBase):
    def read(self, note, **extra):
        with on():
            return self._result(
                self._call("get_note", {"note_type": "personal", "note_id": note.note_id, **extra})
            )

    def read_all(self, note, **extra):
        parts, answers, offset = [], [], 0
        while offset is not None:
            self.assertLess(len(answers), 50, "the parts must advance")
            args = {"include_html": True, **extra}
            if offset:
                args["html_offset"] = offset
            result = self.read(note, **args)
            self.assertFalse(result["isError"], result["content"][0]["text"])
            self.assertLessEqual(len(result["content"][0]["text"]), rl.MCP_RESULT_MAX_CHARS)
            out = result["structuredContent"]
            parts.append(out["html"])
            answers.append(out)
            offset = out.get("html_next_offset")
        return "".join(parts), answers


class LongPageTests(Base):
    def setUp(self):
        super().setUp()
        self.page = long_page(400)
        self.assertGreater(len(self.page), 40_000)
        self.note = self.html_note(self.page)

    def test_the_parts_join_back_into_exactly_the_saved_page(self):
        got, answers = self.read_all(self.note)
        self.assertEqual(got, self.page)
        self.assertGreater(len(answers), 2)
        for out in answers[:-1]:
            self.assertEqual(out["html_total_chars"], len(self.page))
            self.assertTrue(out["truncated"]["has_more"])
            self.assertIn("html", out["truncated"]["fields"])
            self.assertIn(f"html_offset={out['html_next_offset']}", out["truncated"]["next_call"])
            self.assertNotIn("body_markdown", out)
            self.assertEqual(out["html_rev"], 1)
        last = answers[-1]
        self.assertFalse(last["truncated"]["has_more"])
        self.assertNotIn("html_next_offset", last)
        self.assertIn("the last part", last["truncated"]["next_call"])

    def test_a_smaller_max_chars_gives_smaller_parts(self):
        got, answers = self.read_all(self.note, max_chars=5_000)
        self.assertEqual(got, self.page)
        self.assertTrue(all(len(a["html"]) <= 5_000 for a in answers))

    def test_html_offset_alone_asks_for_the_page(self):
        out = self.read(self.note, html_offset=1_000)["structuredContent"]
        self.assertTrue(self.page[1_000:].startswith(out["html"]))

    def test_an_offset_past_the_page_is_refused_in_words(self):
        result = self.read(self.note, html_offset=len(self.page))
        self.assertTrue(result["isError"])
        self.assertIn("past the end", result["content"][0]["text"])

    def test_a_bad_html_offset_is_refused(self):
        result = self.read(self.note, html_offset=-1)
        self.assertTrue(result["isError"])
        self.assertIn("html_offset", result["content"][0]["text"])

    def test_a_later_text_part_with_the_page_asked_never_says_nothing_is_left(self):
        text = self.read(self.note)["structuredContent"]
        total = text.get("body_total_chars", len(text["body_markdown"]))
        self.assertGreater(total, 2_000)
        out = self.read(self.note, include_html=True, offset=total - 500)["structuredContent"]
        self.assertNotIn("html", out)
        self.assertNotIn("html_next_offset", out)
        self.assertTrue(out["truncated"]["has_more"])
        self.assertIn("html_offset=0", out["truncated"]["next_call"])
        # and that call gives the page
        first = self.read(self.note, include_html=True, html_offset=0)["structuredContent"]
        self.assertTrue(self.page.startswith(first["html"]))

    def test_without_include_html_the_answer_has_no_page_and_no_new_field(self):
        out = self.read(self.note)["structuredContent"]
        for key in ("html", "html_total_chars", "html_next_offset"):
            self.assertNotIn(key, out)


class ShortPageTests(Base):
    def test_a_page_that_fits_is_answered_as_before(self):
        note = self.html_note()
        out = self.read(note, include_html=True)["structuredContent"]
        self.assertEqual(out["html"], GOOD)
        self.assertIn("Velocity dropped", out["body_markdown"])
        for key in ("truncated", "html_total_chars", "html_next_offset"):
            self.assertNotIn(key, out)

    def test_an_ordinary_note_ignores_html_offset(self):
        note = self.ordinary_note()
        out = self.read(note, html_offset=3)["structuredContent"]
        self.assertEqual(out["body_format"], "blocknote")
        self.assertNotIn("html", out)


class SwitchTests(Base):
    def props(self):
        return tools.input_schema(tools.BY_NAME["get_note"])["properties"]

    def test_the_argument_is_published_only_with_both_switches_on(self):
        self.assertNotIn("html_offset", self.props())
        with on():
            self.assertIn("html_offset", self.props())
            with override_settings(HTML_NOTES=False):
                self.assertNotIn("html_offset", self.props())

    def test_with_the_limits_off_the_argument_is_unknown_and_the_page_whole(self):
        page = long_page(400)
        note = self.html_note(page)
        out = self.ok("get_note", note_type="personal", note_id=note.note_id, include_html=True)
        self.assertEqual(out["html"], page)
        text = self.refused("get_note", note_type="personal", note_id=note.note_id, html_offset=10)
        self.assertIn("html_offset", text)

    @override_settings(HTML_NOTES=False)
    def test_with_html_notes_off_the_argument_is_unknown(self):
        note = self.ordinary_note()
        with on():
            result = self._result(
                self._call(
                    "get_note",
                    {"note_type": "personal", "note_id": note.note_id, "html_offset": 1},
                )
            )
        self.assertTrue(result["isError"])
        self.assertIn("html_offset", json.dumps(result["content"]))


class NearTheLimitTests(Base):
    """Pages just under and over one answer, with more text than a trimmed part would hold."""

    def test_no_page_size_loses_a_character(self):
        words = "<p>" + "Velocity dropped in week three. " * 20 + "</p>"
        for filler in range(20_000, 24_600, 200):
            page = GOOD.replace("</body>", f"{words}<script>//{'a' * filler}</script></body>")
            with self.subTest(filler=filler):
                note = self.html_note(page)
                got, answers = self.read_all(note)
                self.assertEqual(got, page)
                self.assertFalse(answers[-1].get("truncated", {}).get("has_more", False))


class CrowdedAnswerTests(Base):
    def test_long_comment_threads_do_not_shrink_the_parts(self):
        page = long_page(200)
        note = self.html_note(page)
        threads = [
            {"thread_id": str(i), "resolved": False, "comments": [{"markdown": "note " * 300}]}
            for i in range(30)
        ]
        with mock.patch.object(
            tools, "note_comment_fields", return_value={"comment_threads": threads}
        ):
            got, answers = self.read_all(note)
        self.assertEqual(got, page)
        self.assertLess(len(answers), 5)
        self.assertNotIn("comment_threads", answers[0])
        self.assertIn("comment_threads (left out)", answers[0]["truncated"]["fields"])
        self.assertIn("without include_html", answers[0]["truncated"]["next_call"])
