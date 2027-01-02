"""The notice on the live event (MIP-4133): the same words as the push for every case of the list
of notification cases, nothing at all while the switch is off, and small enough to send."""

from __future__ import annotations

import json
import re
import time
import uuid
from unittest import mock

from django.conf import settings
from django.db import connection
from django.test import override_settings
from django.test.utils import CaptureQueriesContext

from origin.models.chat.unified_models import ChannelMember
from origin.models.common.team_models import TeamMembers
from origin.services import realtime_push, row_notice
from origin.tests import notification_events  # noqa: F401  (fills EVENTS)
from origin.tests.notification_world import MIKA, NotificationWorld, mention, text
from origin.tests.test_notification_cases import CASES, TRAFFIC

RECORDED = json.loads(TRAFFIC.read_text())


def alike(url: str) -> str:
    """`url` without the team and without the ids the server made up, which the harness renames in
    what it captured and not in what this test reads itself."""
    url = url.split("?team=")[0].split("&team=")[0]
    return _MADE_UP.sub("*", url)


_MADE_UP = re.compile(
    r"(?<=/)(\d+|[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})(?=/|$)"
)


def dated(words: str) -> str:
    return re.sub(r"[A-Z][a-z]+ \d{1,2}, \d{4}", "*", words)


class RowNoticeWorld(NotificationWorld):
    # Whether the writes are made as genos-sockets makes them: signed, with the writer's token.
    signed = True

    def as_(self, person):
        client = super().as_(person)
        if self.signed:
            auth = client._credentials["HTTP_AUTHORIZATION"]
            now = str(int(time.time()))
            client.credentials(
                HTTP_AUTHORIZATION=auth,
                HTTP_X_GENOS_TIMESTAMP=now,
                HTTP_X_GENOS_SIGNATURE=realtime_push._sign(
                    settings.SOCKETS_INTERNAL_SECRET,
                    now,
                    realtime_push.relay_body(auth.removeprefix("Bearer ")),
                ),
            )
        return client

    def cards(self) -> list[dict]:
        """The cards sent to open pages by the last event."""
        return [
            body["card"]
            for path, body in self.told
            if path == realtime_push.APP_CARD_PATH
            and body["userId"] == str(MIKA)
            and body["card"]["apps"] == [row_notice.EVERY_PAGE]
        ]

    def out(self, case: dict, **chosen):
        with self.instead():
            switched = {}
            if not case.get("on_at_first", True):
                switched[case["switch"]] = True
            if switched or chosen:
                self.chooses(category_settings=switched, **chosen)
            out = self.happen(case["id"])
            return out, self.cards()


@override_settings(NOTICE_ON_ROWS_ENABLED=True)
class EveryCaseTests(RowNoticeWorld):
    def test_the_live_event_says_what_the_push_says(self):
        wrong, rows_seen, cards_seen = {}, 0, 0
        for case_id, case in CASES.items():
            out, cards = self.out(case)
            rows = [e["data"] for e in out.live if e["event"] == "activity.created"]
            rows_seen += len(rows)
            cards_seen += len(cards)
            notices = [row.get("notice") for row in rows]
            if None in notices:
                wrong[case_id] = "a live row has no notice"
                continue
            said = [n for n in notices if "silent" not in n] + cards
            words = [(n["title"], dated(n["body"]), alike(n["url"])) for n in said]
            pushed = [(p["title"], dated(p["body"]), alike(p["url"])) for p in out.push]
            # A plain chat message stays with the page, which has the message itself: its row
            # announces nothing (the plan of MIP-4133 stops before moving those).
            if case.get("switch") == "chats":
                if said:
                    wrong[case_id] = {"a plain message, and its row said": words}
            # A row or an Inbox item that is pushed says the same words live.
            elif (rows or cards) and any(p not in words for p in pushed):
                wrong[case_id] = {"live": words, "pushed": pushed, "rows": notices}
            if case["shows"] == "nowhere" and said:
                wrong[case_id] = {"nowhere, and said": words}
        self.assertEqual(wrong, {}, json.dumps(wrong, indent=1, ensure_ascii=False))
        # The list has both kinds: a check that saw none would have checked nothing.
        self.assertGreater(rows_seen, 30)
        self.assertGreater(cards_seen, 10)

    def test_a_muted_thing_says_why_it_is_silent(self):
        out, _ = self.out(
            CASES["chat_mention.person"],
            muted_chats=[{"chat_type": 2, "chat_id": "00000000-0000-4000-8000-000000000022"}],
        )
        rows = [e["data"] for e in out.live if e["event"] == "activity.created"]
        self.assertEqual(
            [r["notice"] for r in rows], [{"silent": "the person muted where it happened"}]
        )

    def test_a_writer_who_calls_the_api_reads_no_notice(self):
        """The answer to a direct call holds the rows. A notice there would tell the writer that
        somebody muted them."""
        self.signed = False
        for case_id in ("chat_mention.person", "task_comment_mention.person", "reaction.person"):
            out, _ = self.out(CASES[case_id])
            rows = [e["data"] for e in out.live if e["event"] == "activity.created"]
            self.assertTrue(rows, case_id)
            self.assertEqual([r for r in rows if "notice" in r], [], case_id)

    def test_a_card_that_fails_costs_no_push(self):
        with (
            mock.patch.object(row_notice, "openable_team_id", side_effect=RuntimeError("no")),
            self.assertLogs("origin.services.row_notice", "WARNING"),
        ):
            out, cards = self.out(CASES["join_team_request.person"])
        self.assertEqual(cards, [])
        self.assertTrue(out.push)

    def test_one_read_of_preferences_and_none_per_row(self):
        """A message to a group files a row per member: the notices ask for them together."""

        def queries(people):
            with self.instead():
                more = [self.person(uuid.uuid4(), f"P{people}-{n}") for n in range(people)]
                for person in more:
                    TeamMembers.objects.create(team=self.team, attendee=person)
                    ChannelMember.objects.create(channel=self.group, user=person, role="member")
                with CaptureQueriesContext(connection) as seen:
                    self.says(self.aoi, self.group, *[mention(p) for p in more], text("look"))
                asked = [
                    q for q in seen.captured_queries if "notificationpreference" in q["sql"].lower()
                ]
                return len(asked)

        with mock.patch("origin.services.webpush_dispatch.dispatch_push_for_activities"):
            with override_settings(NOTICE_ON_ROWS_ENABLED=False):
                off_small, off_large = queries(2), queries(6)
            on_small, on_large = queries(2), queries(6)
        self.assertEqual(on_small - off_small, 1)
        self.assertEqual(on_large - off_large, 1)


class SwitchOffTests(RowNoticeWorld):
    def test_off_is_the_default_and_the_live_events_are_as_recorded(self):
        for case_id in ("chat_mention.person", "task_comment_mention.person"):
            out, cards = self.out(CASES[case_id])
            self.assertEqual(cards, [])
            self.assertEqual(out.live, RECORDED[case_id]["live"])

    def test_a_failure_leaves_the_rows_as_they_were(self):
        with (
            override_settings(NOTICE_ON_ROWS_ENABLED=True),
            mock.patch.object(row_notice, "activity_notice", side_effect=RuntimeError("no")),
            self.assertLogs("origin.services.row_notice", "WARNING"),
        ):
            out, _ = self.out(CASES["chat_mention.person"])
        self.assertEqual(out.live, RECORDED["chat_mention.person"]["live"])


class SizeTests(RowNoticeWorld):
    def test_a_row_too_large_for_sockets_goes_without_its_notice(self):
        row = {"notice": {"title": "t"}, "text": "x" * 16200}
        payload = realtime_push._within_limit({"userId": str(MIKA), "activity": dict(row)})
        self.assertIn("notice", payload["activity"])
        row["text"] = "x" * 16350
        payload = realtime_push._within_limit({"userId": str(MIKA), "activity": dict(row)})
        self.assertNotIn("notice", payload["activity"])
