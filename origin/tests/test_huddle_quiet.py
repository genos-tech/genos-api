"""MIP-3953: after "Not now", or three unanswered calls in ten minutes, the same caller's next calls
in that direct message are quiet for the person called: no ringing push, and the live list says so.
"""

from unittest import mock

from origin.models.chat.unified_models import ChannelKind
from origin.models.common.team_models import TeamMembers
from origin.services import huddle_notices, huddle_quiet
from origin.tests.huddle_support import LIVE_URL, NOW
from origin.tests.test_huddle_notices import NoticeCase, dismiss_url

MINUTE = 60


class QuietCase(NoticeCase):
    def setUp(self):
        super().setUp()
        self.clock = 1_000_000.0
        for target, name, value in (
            (huddle_quiet, "_now", lambda: self.clock),
            # The calls of a test follow each other at once.
            (huddle_notices, "TOLD_SECONDS", 0),
        ):
            patcher = mock.patch.object(target, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        self.calls = 0

    def call(self, person=None, chat=None):
        """A new call, a minute after the last one. Returns the caller's row."""
        self.calls += 1
        self.clock += MINUTE
        self.cards.clear()
        return self.committed(
            self.enter, person or self.user, chat or self.dm, at=NOW + self.calls * MINUTE
        )

    def give_up(self, row):
        self.committed(
            self.leave,
            row,
            joined=NOW + self.calls * MINUTE,
            at=NOW + self.calls * MINUTE + 20,
        )

    def missed(self, person=None, chat=None):
        row = self.call(person, chat)
        self.give_up(row)
        return row

    def decline(self, row, person=None):
        answer = self.committed(
            self.as_user(person or self.user2).post, dismiss_url(row.huddle_id), {}, format="json"
        )
        self.assertEqual(answer.status_code, 204)

    def quiet(self, person=None):
        return self.as_user(person or self.user2).get(LIVE_URL).json()["quiet"]

    def assert_rings(self, row, person=None):
        (card,) = self.to(person or self.user2)
        self.assertIs(card["payload"].get("requireInteraction"), True)
        self.assertNotIn("silent", card["payload"])
        self.assertEqual(card["urgency"], "high")
        self.assertNotIn(str(row.huddle_id), self.quiet(person))

    def assert_quiet(self, row, person=None):
        (card,) = self.to(person or self.user2)
        payload = card["payload"]
        self.assertIs(payload["silent"], True)
        self.assertNotIn("requireInteraction", payload)
        self.assertNotIn("urgency", card)
        self.assertEqual([a["action"] for a in payload["actions"]], ["join"])
        self.assertEqual(payload["huddle"]["huddleId"], str(row.huddle_id))
        self.assertIn(str(row.huddle_id), self.quiet(person))


class NotNowTests(QuietCase):
    def test_the_next_call_is_quiet_and_can_still_be_joined(self):
        first = self.call()
        self.assert_rings(first)
        self.decline(first)
        self.give_up(first)
        row = self.call()
        self.assert_quiet(row)
        self.assertEqual(self.join(self.user2, self.dm).status_code, 200)

    def test_it_rings_again_after_ten_minutes(self):
        first = self.call()
        self.decline(first)
        self.give_up(first)
        self.clock += 10 * MINUTE
        self.assert_rings(self.call())

    def test_closing_a_missed_notice_is_not_a_not_now(self):
        self.decline(self.missed())
        self.assert_rings(self.call())

    def test_coming_into_a_call_of_the_chat_ends_it(self):
        first = self.call()
        self.decline(first)
        answered = self.committed(self.enter, self.user2, self.dm, at=NOW + MINUTE + 5)
        self.committed(self.leave, answered, joined=NOW + MINUTE + 5, at=NOW + MINUTE + 10)
        self.give_up(first)
        self.assert_rings(self.call())

    def test_the_other_persons_calls_are_not_affected(self):
        first = self.call()
        self.decline(first)
        self.give_up(first)
        self.assert_rings(self.call(self.user2), self.user)

    def test_another_chat_is_not_affected(self):
        third = self.make_user("third")
        TeamMembers.objects.create(team=self.team, attendee=third)
        other = self.make_chat(third, self.user2, kind=ChannelKind.DM)
        first = self.call()
        self.decline(first)
        self.give_up(first)
        self.assert_rings(self.call(third, other))


class UnansweredTests(QuietCase):
    def test_the_fourth_call_within_ten_minutes_is_quiet(self):
        for _ in range(3):
            row = self.missed()
            self.assertNotIn(str(row.huddle_id), self.quiet())
        self.assert_quiet(self.call())

    def test_the_third_still_rings(self):
        self.missed()
        self.missed()
        self.assert_rings(self.call())

    def test_it_rings_again_after_ten_minutes(self):
        for _ in range(3):
            self.missed()
        self.clock += 10 * MINUTE
        self.assert_rings(self.call())

    def test_a_quiet_call_does_not_extend_it(self):
        for _ in range(3):
            self.missed()
        for _ in range(8):
            self.missed()
        self.assert_rings(self.call())

    def test_an_answered_call_starts_the_count_again(self):
        self.missed()
        self.missed()
        first = self.call()
        answered = self.committed(self.enter, self.user2, self.dm, at=NOW + self.calls * 60 + 5)
        self.committed(
            self.leave, answered, joined=NOW + self.calls * 60 + 5, at=NOW + self.calls * 60 + 10
        )
        self.give_up(first)
        self.assert_rings(self.call())

    def test_the_missed_card_of_a_quiet_call_is_quiet_too(self):
        for _ in range(3):
            self.missed()
        row = self.call()
        self.cards.clear()
        self.give_up(row)
        (card,) = self.to(self.user2)
        self.assertEqual(card["payload"]["title"], f"Missed huddle from {self.user.username}")
        self.assertIs(card["payload"]["silent"], True)

    def test_a_group_is_as_before(self):
        for _ in range(4):
            row = self.call(chat=self.chat)
            self.give_up(row)
            self.committed(self.finish, row.huddle)
        self.assertEqual(self.quiet(), [])
