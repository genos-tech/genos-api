"""A scheduled skill report is written in its owner's language (MIP-3936): the fixed lines, in each
of the app's seven languages, and the answer language the model is asked for."""

from __future__ import annotations

from string import Formatter
from unittest import mock

from origin.models.chat.unified_models import Channel, ChannelKind, ChannelMember
from origin.models.common.inbox_models import InboxItems
from origin.search_engine.agent import controller
from origin.search_engine.agent.languages import LANGUAGE_NAMES
from origin.services import schedule_strings
from origin.tests.spend_limit_support import over_the_monthly_budget
from origin.tests.test_schedule_run_skill import Agent, Base, authoritative

OTHERS = [code for code in LANGUAGE_NAMES if code != "en"]


def _fields(text: str) -> set[str]:
    return {name for _, name, _, _ in Formatter().parse(text) if name}


class Words(Base):
    def speak(self, code):
        self.user.language = code
        self.user.save(update_fields=["language"])

    def latest(self):
        return InboxItems.objects.filter(receiver_id=self.user.pk).order_by("-item_id").first()

    def text_of_a_run(self, sched):
        self.execute(sched)
        return self.latest().item_body["text"]

    def test_every_language_has_every_line_with_the_same_placeholders(self):
        english = schedule_strings.words("en")
        for code in OTHERS:
            with self.subTest(code):
                theirs = schedule_strings.words(code)
                self.assertEqual(set(theirs), set(english))
                for key, line in english.items():
                    self.assertNotEqual(theirs[key], line, key)
                    self.assertEqual(_fields(theirs[key]), _fields(line), key)

    def test_no_or_unknown_language_is_english(self):
        for code in (None, "", "xx"):
            with self.subTest(code):
                self.assertEqual(schedule_strings.words(code), schedule_strings.words("en"))

    def test_the_model_is_asked_for_the_owners_language(self):
        sched = self.schedule(self.skill())
        for code in LANGUAGE_NAMES:
            with self.subTest(code):
                self.speak(code)
                self.execute(sched)
                self.assertEqual(self.agent.calls[-1]["ctx"].locale, code)

    def test_a_run_without_credits(self):
        sched = self.schedule(self.skill())
        with (
            authoritative(),
            mock.patch("origin.search_engine.credit_ledger.balance_milli", return_value=0),
        ):
            for code in LANGUAGE_NAMES:
                with self.subTest(code):
                    self.speak(code)
                    self.assertEqual(
                        self.text_of_a_run(sched), schedule_strings.words(code)["no_credits"]
                    )

    def test_a_run_over_the_monthly_limit(self):
        sched = self.schedule(self.skill())
        with over_the_monthly_budget():
            for code in LANGUAGE_NAMES:
                with self.subTest(code):
                    self.speak(code)
                    self.assertEqual(
                        self.text_of_a_run(sched), schedule_strings.words(code)["monthly_limit"]
                    )

    def test_the_demo_limit_and_the_switched_off_run(self):
        sched = self.schedule(self.skill())
        for skip, key in (("demo_limit", "demo_limit"), ("operator_off", "unavailable")):
            with mock.patch(
                "origin.services.schedule_jobs.run_skill._skip_code", return_value=skip
            ):
                for code in LANGUAGE_NAMES:
                    with self.subTest(f"{key} {code}"):
                        self.speak(code)
                        self.assertEqual(
                            self.text_of_a_run(sched), schedule_strings.words(code)[key]
                        )

    def test_a_run_that_could_not_answer(self):
        sched = self.schedule(self.skill())
        cases = {
            "failed_run": Agent(error="provider words"),
            "failed_write": Agent(paused=True),
            "failed_empty": Agent(answer=" "),
        }
        for key, agent in cases.items():
            for code in LANGUAGE_NAMES:
                with (
                    self.subTest(f"{key} {code}"),
                    mock.patch.object(controller, "run_agent", agent),
                ):
                    self.speak(code)
                    self.assertEqual(self.text_of_a_run(sched), schedule_strings.words(code)[key])

    def test_a_run_that_stopped_early(self):
        self.agent.error = controller.CREDITS_EXHAUSTED_MESSAGE
        sched = self.schedule(self.skill())
        for code in LANGUAGE_NAMES:
            with self.subTest(code):
                self.speak(code)
                self.assertEqual(
                    self.text_of_a_run(sched),
                    schedule_strings.words(code)["stopped_early"].format(
                        summary="Three things need you this week."
                    ),
                )

    def test_an_answer_with_no_first_line(self):
        self.agent.answer = "- one thing"
        sched = self.schedule(self.skill())
        for code in LANGUAGE_NAMES:
            with self.subTest(code):
                self.speak(code)
                self.assertEqual(
                    self.text_of_a_run(sched), schedule_strings.words(code)["answer_below"]
                )

    def test_the_cost_item_of_a_report_posted_in_a_chat(self):
        channel = Channel.objects.create(
            team=self.team, kind=ChannelKind.GM, title="Reports", owner=self.user, is_private=True
        )
        ChannelMember.objects.create(channel=channel, user=self.user)
        sched = self.schedule(self.skill(), deliver_channel_id=channel.id)
        for code in LANGUAGE_NAMES:
            with self.subTest(code):
                self.speak(code)
                words = schedule_strings.words(code)
                self.assertEqual(
                    self.text_of_a_run(sched),
                    words["posted_in"].format(where="Reports", cost=self.expected_cost(words)),
                )

    def expected_cost(self, words):
        ai = self.latest().item_optionals["ai"]
        if not ai.get("metered") or (ai["credits_milli"] < 5 and ai.get("lower_bound")):
            return words["not_measured"]
        key = "usage_at_least" if ai.get("lower_bound") else "usage"
        return words[key].format(credits=f"{ai['credits_milli'] / 1000:.2f}")
