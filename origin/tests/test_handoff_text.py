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


#: A qualifier on the label, a person or the master session as the label, "Closes it".
QUALIFIED = """**Hand-off, 2030-01-01 (agent b). Built and pushed, off until the shop opens.**

1. **Why it waits:** the shop is not open yet.
2. **Who, now:** the front desk sends [the poster](https://example.com/poster).
3. **Who, at the opening: Sam.** One step: tell the front desk.
4. **Then the master session:** prints the leaflets.
5. **When:** check 2030-01-10 (proposed).
6. **Closes it:** the poster hangs in the window.

**Checked:** the spelling."""

ACTORS = """**Hand-off, 2030-01-01 (agent b). The order is ready, never sent.**

**What is possible now:** the printer takes A2.

1. **Why it waits:** only the printer can show the colour.
2. **Master session:** join it into the next order.
3. **Sam, at the shop, any day before March:**
    - Open the drawer.
    - Take the sample.

(I could not see the drawer.)

1. **When:** with the next order; check 2030-02-15 (proposed).
2. **Closes it:** the printer accepts one order."""

HEADLINES = """**Switched on, 2030-01-01.**

**Done and checked**

- The door code works.

**Why it stays open**

1. **One test order** has not been sent. **Who:** Sam. **When:** by 2030-01-03.
2. **The old sign** is still up. **Who:** the front desk. **Check:** 2030-01-03.

**Closes when:** the test order is answered."""


def read(markdown, names=("Sam",)):
    """As a stored comment is read: to blocks and back."""
    text = handoff_text.plain(blocks_to_markdown(markdown_to_blocks(markdown)))
    return handoff_text.parse(text, names), text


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
        for piece in (
            "\\[",
            "[\\",
            "**",
            "> ",
            "```",
            "- Who: ",
            "check 2030-",
            "**Sam, ",
            "**then ",
            "**Who (",
        ):
            handoff_text.parse(handoff_text.plain(piece * 40_000), ("Sam",))
            handoff_text.check_date({"next": piece * 2_000})
        # A long run of spaces after anything a pattern starts with.
        for start in (
            "**who",
            "**who,",
            "who,",
            "- who",
            "**Sam,",
            "**@x,",
            "**who (",
            "## why",
            "hand-off",
            "**hand-off",
            "hand-off for x",
            "Status: a",
            "check",
        ):
            text = handoff_text.plain(start + " " * 40_000 + "x")
            handoff_text.parse(text, ("Sam",))
            handoff_text.is_titled(text)
            handoff_text.check_date({}, text)
        self.assertLess(time.monotonic() - started, 5)


class ShapeTests(SimpleTestCase):
    """The shapes that read as "none found", or left an older hand-off in place (MIP-4215)."""

    def test_a_qualified_label_and_closes_it(self):
        slots, _ = read(QUALIFIED)
        self.assertEqual(slots["why"], "the shop is not open yet.")
        self.assertIn("(now) the front desk sends the poster.", slots["who"])
        self.assertIn("(at the opening) Sam. One step", slots["who"])
        self.assertIn("Then the master session: prints the leaflets.", slots["who"])
        self.assertEqual(slots["next"], "the poster hangs in the window.")
        self.assertEqual(handoff_text.check_date(slots).on, date(2030, 1, 10))

    def test_the_master_session_and_a_person_as_labels(self):
        slots, _ = read(ACTORS)
        self.assertIn("Master session: join it into the next order.", slots["who"])
        self.assertIn("Sam, at the shop, any day before March:", slots["who"])
        self.assertIn("Take the sample.", slots["who"])
        self.assertNotIn("could not see", slots["who"])
        self.assertEqual(slots["what"], "")
        self.assertEqual(slots["next"], "the printer accepts one order.")

    def test_a_bold_line_as_a_label_and_a_check_label(self):
        slots, _ = read(HEADLINES)
        self.assertIn("One test order has not been sent.", slots["why"])
        self.assertEqual(slots["next"], "the test order is answered.")
        self.assertIn("check 2030-01-03", slots["when"])
        self.assertEqual(handoff_text.check_date(slots).on, date(2030, 1, 3))

    def test_other_labels_people_write(self):
        cases = {
            "**Who:** Sam. **Next date:** 2030-01-09 (proposed), check again 2030-01-16.": (
                "when",
                "next date 2030-01-09 (proposed), check again 2030-01-16.",
            ),
            "**Who:** Sam. **When (proposed):** order by 2030-01-04.": (
                "when",
                "(proposed) order by 2030-01-04.",
            ),
            "1. **Why it waits:** paint.\n2. **Who:** Sam.\n3. **Then:** it is hung.": (
                "next",
                "it is hung.",
            ),
            "**Why it is still pending:** paint. **Who:** Sam.": ("why", "paint."),
            "Who, for now: Sam.\nWhen: Friday.": ("who", "(for now) Sam."),
            "**Who: Sam.** **When: Friday.**": ("when", "Friday."),
            "**@Sam:** pick the paper.\n\n**When:** Friday.": ("who", "@Sam: pick the paper."),
        }
        for text, (point, words) in cases.items():
            with self.subTest(text=text):
                self.assertEqual(read(text)[0].get(point), words)

    def test_a_comment_titled_hand_off_counts_whatever_it_labels(self):
        for text in (
            "**Hand-off, 2030-01-01 (agent b).** Nothing changed since the last one.",
            "## Hand-off\n\nThe poster is at the printer.",
            "**Newer hand-off** (agent b): use the other order.",
            "**Hand-off to Sam:** the keys are in the drawer.",
            "Hand-off for Sam\n\nMerge it.",
            "Handover, 2030-01-01: Sam has the keys.",
            "**引き継ぎ**：ポスターは印刷中です。",
        ):
            with self.subTest(text=text):
                self.assertTrue(handoff_text.is_titled(read(text)[1]))
        slots, _ = read("**Hand-off** (agent b).\n\n**Who:** Sam.")
        self.assertEqual(slots, {"who": "Sam."})

    def test_talk_about_hand_offs_is_not_titled(self):
        for text in (
            "Hand-off rules are fixed and tested.",
            "Hand-off note updated with the new price.",
            "The hand-off above stands.",
            "Hand-off (above) still stands, no change.",
            "Hand-off note, see above, looks good to me.",
            "Handoff - the button is broken on Safari.",
            "Hand-off: parser fixed, all tests pass.",
            "Hand-offs are read by rules now.",
            "Status: WIP → Pending: Hand-off: see the next comment.",
        ):
            with self.subTest(text=text):
                self.assertFalse(handoff_text.is_titled(read(text)[1]))

    def test_bold_words_that_only_look_like_the_new_labels(self):
        for text in (
            "**Check:** the totals match the sheet. **Who:** Sam.",
            "**Master session review (2030-01-01):** I read it. **Next:** it joins the order.",
            "**Sam.** Thanks for the sample.\n\n**When:** 2030-01-02.",
            "**Merged by the master session:** all good. **When:** 2030-01-02.",
            "Sam: can you look? When: whenever.",
            "**Then** we waited. **Who** knows.",
            "**Sam:** approved the copy.\n\n**Next:** I print it.",
            "**@Sam:** thanks!\n\n**Waiting for:** nothing.",
            "**What:** fixed it\n\n**Why:** tabs broke it\n\nNext, I ran the checks: all pass.",
        ):
            with self.subTest(text=text):
                self.assertEqual(read(text)[0], {})

    def test_a_mention_of_two_words_and_a_name_with_an_honorific(self):
        for name, text in (
            ("Sam Lee", "**@Sam Lee:** try it.\n\n**When:** 2030-01-02."),
            ("田中", "**田中さん:** 確認する。\n\n**いつ:** 2030-01-02"),
        ):
            with self.subTest(name=name):
                self.assertIn("who", read(text, (name,))[0])

    def test_a_name_that_is_a_label_word_stays_a_label(self):
        slots, _ = read("**Who:** Sam. **Next:** the order.\n\n**When:** Friday.", ("Next",))
        self.assertEqual(slots["next"], "the order.")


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

    def test_a_check_date_named_under_another_point(self):
        found = handoff_text.check_date(
            {"who": "Sam", "next": "by 2030-01-09; check again 2030-01-11."}
        )
        self.assertEqual((found.on, found.named), (date(2030, 1, 11), True))
        found = handoff_text.check_date({"who": "Sam", "next": "2030-01-09 (proposed)."})
        self.assertEqual(found.on, date(2030, 1, 9))
        self.assertIsNone(handoff_text.check_date({"next": "ship what was built 2029-01-01."}))
        found = handoff_text.check_date({}, "Nothing new. Check again 2030-01-12.")
        self.assertEqual(found.on, date(2030, 1, 12))

    def test_the_latest_named_date_and_none_from_why(self):
        found = handoff_text.check_date({"when": "check 2030-05-09 (was: check 2030-05-02)."})
        self.assertEqual(found.on, date(2030, 5, 9))
        slots = {"who": "Sam", "why": "I meant to check again 2030-12-01.", "next": "merge."}
        self.assertIsNone(handoff_text.check_date(slots))
        found = handoff_text.check_date({}, "Waits for Sam. Check again **2030-01-12**.")
        self.assertEqual(found.on, date(2030, 1, 12))

    def test_a_date_with_no_year_and_an_impossible_one_are_not_judged(self):
        self.assertIsNone(handoff_text.check_date({"when": "Friday 1/4, or 2030-02-31."}))
