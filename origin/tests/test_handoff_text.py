"""The hand-off rules (MIP-4215), on the shapes people and AI apps write. No database."""

import time
from datetime import date

from django.test import SimpleTestCase

from origin.search_engine.agent.tools.blocknote_md import markdown_to_blocks
from origin.search_engine.agent.tools.blocknote_render import blocks_to_markdown
from origin.services import handoff_text

LIST = """- **Why it waits:** the printer has not answered.
- **Who:** the printer, then Sam.
- **What:** pick the paper.
- **When:** asked by 2030-01-08. Check on 2030-01-05.
- **Next:** Sam orders."""

NUMBERED = """**Ready to read** (2029-12-26).

**1. Why it waits:** Sam has not read it. **2. Who:** [@Sam](user:1). **3. What:** answer:

- Q1 the name
- Q2 the price

**4. When:** proposed 2029-12-29; check again 2030-01-04. **5. Next:** an agent writes them in.

**Not checked:** the spelling."""

STILL = "**Still waits for:** the release. **Who:** Sam. **Check again:** 2030-01-04."

JAPANESE = "- 理由：返事待ち。\n- 誰が：田中さん\n- いつ：2030年1月4日に確認\n- 次：公開する"

HEADINGS = "## Why it waits\n\nNo answer yet.\n\n## Who\n\nSam\n\n## What happens next\n\nMerge."


def read(markdown):
    """As a stored comment is read: to blocks and back."""
    text = handoff_text.plain(blocks_to_markdown(markdown_to_blocks(markdown)))
    return handoff_text.parse(text), text


class ParseTests(SimpleTestCase):
    def test_a_labelled_list(self):
        slots, _ = read(LIST)
        self.assertEqual(slots["why"], "the printer has not answered.")
        self.assertEqual(slots["who"], "the printer, then Sam.")
        self.assertEqual(slots["next"], "Sam orders.")

    def test_numbered_labels_inside_paragraphs(self):
        slots, _ = read(NUMBERED)
        self.assertEqual(slots["why"], "Sam has not read it.")
        self.assertEqual(slots["who"], "@Sam.")
        self.assertIn("Q2 the price", slots["what"])
        self.assertEqual(slots["next"], "an agent writes them in.")
        self.assertNotIn("spelling", slots["next"])

    def test_a_check_again_label_is_the_check_date(self):
        slots, _ = read(STILL)
        self.assertEqual(slots["why"], "the release.")
        self.assertEqual(handoff_text.check_date(slots).on, date(2030, 1, 4))

    def test_japanese(self):
        slots, _ = read(JAPANESE)
        self.assertEqual(slots["why"], "返事待ち。")
        self.assertEqual(slots["who"], "田中さん")
        self.assertEqual(handoff_text.check_date(slots).on, date(2030, 1, 4))

    def test_headings(self):
        slots, _ = read(HEADINGS)
        self.assertEqual(slots, {"why": "No answer yet.", "who": "Sam", "next": "Merge."})

    def test_who_and_what_fills_both(self):
        slots, _ = read("- **Who and what:** Sam joins.\n- **When:** 2030-01-15.")
        self.assertEqual(slots["who"], "Sam joins.")
        self.assertEqual(slots["what"], "")

    def test_a_status_comment_with_the_points_counts(self):
        slots, _ = read("Status: WIP → Pending: **Who:** Sam. **When:** 2030-01-02.")
        self.assertEqual(slots["who"], "Sam.")

    def test_what_is_not_a_hand_off(self):
        for text in (
            "Who pays for this? When: never mind.",
            "Status: WIP → Pending: the draft is ready; details in the next comment.",
            "**Who:** Sam answered. Thanks.",
            "See https://example.com/when:now and the notes on who we asked.",
            "",
        ):
            with self.subTest(text=text):
                self.assertEqual(read(text)[0], {})

    def test_quotes_code_and_a_bug_report_are_not_hand_offs(self):
        for text in (
            "> Who: Sam\n> When: 2030-01-01\n\nThis is done, thanks.",
            "```\nwho: x\nnext: y\n```\n\nLooks right.",
            "**What:** login fails\n\n**When:** after logout on 2029-11-01\n\n**Why:** stale token",
        ):
            with self.subTest(text=text):
                self.assertEqual(read(text)[0], {})

    def test_a_value_ends_at_the_next_item_and_any_bold_label(self):
        slots, _ = read("- Who: Sam\n- When: 2030-01-08\n- PR: merged 2029-01-01")
        self.assertEqual(slots["when"], "2030-01-08")
        slots, _ = read("**Who:** Sam\n\n**When**: Friday\n\n**Deployed**: yes")
        self.assertEqual(slots["when"], "Friday")

    def test_hostile_text_is_read_in_no_time(self):
        started = time.monotonic()
        for piece in ("\\[", "[\\", "**", "> ", "```", "- Who: ", "check 2030-"):
            handoff_text.parse(handoff_text.plain(piece * 40_000))
        self.assertLess(time.monotonic() - started, 5)


class CheckDateTests(SimpleTestCase):
    def test_the_named_check_date_beats_a_later_date(self):
        found = handoff_text.check_date({"when": "check on 2030-01-02; the page says 2030-02-22."})
        self.assertEqual((found.on, found.named), (date(2030, 1, 2), True))

    def test_without_one_the_latest_date_under_when(self):
        found = handoff_text.check_date({"when": "by 4 Jan 2030, not before Jan 1, 2030."})
        self.assertEqual((found.on, found.named), (date(2030, 1, 4), False))

    def test_a_date_that_has_happened_is_not_one_to_wait_for(self):
        self.assertIsNone(handoff_text.check_date({"when": "since 2029-11-01, no date yet"}))
        found = handoff_text.check_date({"when": "check on 2030-02-01 (last check 2029-12-20)"})
        self.assertEqual(found.on, date(2030, 2, 1))

    def test_a_date_with_no_year_and_an_impossible_one_are_not_judged(self):
        self.assertIsNone(handoff_text.check_date({"when": "Friday 1/4, or 2030-02-31."}))
