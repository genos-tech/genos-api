"""Notifications outside Genos are said in the reader's language (MIP-4128).

Every case of the list is run with the account in Japanese and the phone in French: a browser card
and an email follow the account, a phone its own.
"""

from __future__ import annotations

import json
import re
from types import SimpleNamespace

from django.test import SimpleTestCase

from origin.models.chat.unified_models import ActivityType
from origin.models.common.notification_models import AppPushDevice
from origin.services import email_send_access, notice_titles
from origin.services.activity_minimal_card import minimal_title, minimal_url
from origin.tests import test_notification_cases
from origin.tests.notification_world import NotificationWorld
from origin.tests.test_notification_cases import CASES, TRAFFIC

RECORDED = json.loads(TRAFFIC.read_text())

# Titles that are nobody's to translate.
NOT_OURS = {
    "Aoi",  # a direct message: the sender's name
    "Your day",  # a report's own headline
    "CI failed",  # the words this list's own event gives its notice
}


class TableTests(SimpleTestCase):
    def test_every_entry_says_something_in_all_seven_languages(self):
        for key, words in notice_titles._WORDS.items():
            with self.subTest(key=key):
                self.assertEqual(len(words), len(notice_titles.LANGUAGES))
                self.assertTrue(all(w.strip() for w in words))

    def test_a_translation_takes_only_what_the_english_takes(self):
        for key, words in notice_titles._WORDS.items():
            names = set(re.findall(r"\{(\w+)\}", words[0]))
            for language, template in zip(notice_titles.LANGUAGES, words):
                with self.subTest(key=key, language=language):
                    self.assertLessEqual(set(re.findall(r"\{(\w+)\}", template)), names)

    def test_english_unless_the_language_is_known(self):
        words = notice_titles.say("mentioned", actor="Aoi")
        self.assertEqual(words, "Aoi mentioned you")
        for language in (None, "", "de", "en-GB"):
            self.assertEqual(words.in_language(language), "Aoi mentioned you")
        self.assertEqual(words.in_language("ja-JP"), "Aoi があなたをメンションしました")

    def test_what_a_person_wrote_stays_and_our_own_names_do_not(self):
        someone = notice_titles.say("someone")
        said = notice_titles.say("in_chat", actor=someone, chat="{actor} Design")
        self.assertEqual(said.in_language("es"), "Alguien en {actor} Design")

    def test_an_ai_app_title_names_a_task_as_the_english_one_does(self):
        meta = {
            "verb": "created",
            "kind": "task",
            "count": 1,
            "items": [{"displayId": "WEB-7", "title": "Fix the login page"}],
        }
        words = notice_titles.ai_app("Claude", meta)
        self.assertEqual(words, "Claude created task WEB-7")
        self.assertEqual(words.in_language("ja"), "Claude がタスク WEB-7 を作成しました")

    def test_a_stored_title_is_said_again_only_while_it_reads_the_same(self):
        words = notice_titles.say("pr_ready")
        again = notice_titles.stored(words.spec, "Ready to merge")
        self.assertEqual(notice_titles.in_language(again, "ja"), "マージできます")
        for spec in (words.spec, None, {}, {"key": "gone"}):
            kept = notice_titles.stored(spec, "Something else")
            self.assertEqual(notice_titles.in_language(kept, "ja"), "Something else")

    def test_a_card_for_a_task_one_cannot_open_is_known_in_any_language(self):
        """The email send check knows such a row by its title; not knowing it would drop it."""
        for actor in ("Aoi", "Someone"):
            for language in notice_titles.LANGUAGES:
                row = SimpleNamespace(
                    activity=SimpleNamespace(
                        activity_type=ActivityType.MENTION, surface_type=5, meta={}
                    ),
                    url=minimal_url(5),
                    actor_name=actor,
                    title=notice_titles.in_language(minimal_title(actor, 5), language),
                )
                with self.subTest(actor=actor, language=language):
                    self.assertTrue(email_send_access._is_minimal_card(row))


class EveryCaseTests(NotificationWorld):
    def test_no_title_is_left_in_english(self):
        self.mika.language = "ja"
        self.mika.save(update_fields=["language"])
        AppPushDevice.objects.filter(user_id=self.mika.id).update(language="fr")
        wrong, seen = {}, {"push": 0, "phone": 0, "email": 0}
        for case_id, case in CASES.items():
            out = test_notification_cases.NotificationCaseTests.out(self, case)
            # The account is Japanese and the phone French: a phone is not said the account's.
            japanese = {p["title"] for p in out.push} - NOT_OURS
            if stuck := [p["title"] for p in out.phone if p["title"] in japanese]:
                wrong[f"{case_id} phone in the account's language"] = stuck
            for channel in seen:
                english = [p["title"] for p in RECORDED[case_id].get(channel, [])]
                said = [p["title"] for p in getattr(out, channel)]
                if len(said) != len(english):
                    wrong[f"{case_id} {channel}"] = {"said": said, "in English": english}
                    continue
                seen[channel] += len(said)
                left = [t for t, was in zip(said, english) if t == was and was not in NOT_OURS]
                if left:
                    wrong[f"{case_id} {channel}"] = left
        self.assertEqual(wrong, {}, json.dumps(wrong, indent=1, ensure_ascii=False))
        # A check that saw nothing would have checked nothing.
        self.assertGreater(min(seen.values()), 30, seen)
