"""The iPhone stays quiet while the person works in Genos on a computer (MIP-4121)."""

import json
import uuid
from unittest import mock

from django.core.cache import cache
from django.test import SimpleTestCase

from origin.models.chat.unified_models import Channel, ChannelKind, Message
from origin.models.common.notification_models import AppPushDevice, PushSubscription
from origin.models.common.team_models import TeamMaster, TeamMembers
from origin.models.common.user_models import CustomUser
from origin.services import (
    app_push_message,
    presence,
    push_registrations,
    webpush_dispatch,
)
from origin.services.linked_app import SETTING
from origin.tests.test_app_push import PhonePushBase

BEAT = "/api/v2/user/presence/heartbeat/"
_MAC = "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7)"
_WEBKIT = "AppleWebKit/605.1.15 (KHTML, like Gecko)"
_BLINK = "AppleWebKit/537.36 (KHTML, like Gecko)"
CHROME_MAC = f"{_MAC} {_BLINK} Chrome/143.0.0.0 Safari/537.36"
EDGE_WINDOWS = (
    f"Mozilla/5.0 (Windows NT 10.0; Win64; x64) {_BLINK} Chrome/143.0.0.0 Safari/537.36 "
    "Edg/143.0.0.0"
)
MAC_APP = f"{_MAC} {_BLINK} Genos/0.8.7 Chrome/142.0.0.0 Electron/39.2.0 Safari/537.36"
# Safari on a Mac and on an iPad say exactly this.
SAFARI_MAC_OR_IPAD = f"{_MAC} {_WEBKIT} Version/26.0 Safari/605.1.15"
IPHONE = (
    f"Mozilla/5.0 (iPhone; CPU iPhone OS 18_7 like Mac OS X) {_WEBKIT} Version/26.0 "
    "Mobile/15E148 Safari/604.1"
)

COMPUTERS = {
    "Chrome on a Mac": CHROME_MAC,
    "Edge on Windows": EDGE_WINDOWS,
    "the Mac app": MAC_APP,
    "Firefox on a Mac": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10.15; rv:146.0) "
    "Gecko/20100101 Firefox/146.0",
    "Firefox on Windows": "Mozilla/5.0 (Windows NT 10.0; Win64; x64; rv:146.0) "
    "Gecko/20100101 Firefox/146.0",
    "a Chromebook": f"Mozilla/5.0 (X11; CrOS x86_64 14541.0.0) {_BLINK} Chrome/143.0.0.0 "
    "Safari/537.36",
}
NOT_SURELY_COMPUTERS = {
    "nothing": "",
    "an iPhone": IPHONE,
    "Safari on a Mac or an iPad": SAFARI_MAC_OR_IPAD,
    "an older iPad": f"Mozilla/5.0 (iPad; CPU OS 12_5 like Mac OS X) {_WEBKIT} Version/12.1 "
    "Mobile/15E148 Safari/604.1",
    "Chrome on an iPad, desktop pages": f"{_MAC} {_WEBKIT} CriOS/143.0 Version/11.1.1 "
    "Safari/605.1.15",
    "Firefox on an iPad, desktop pages": f"{_MAC} {_WEBKIT} FxiOS/146.0 Safari/605.1.15",
    "Edge on an iPad, desktop pages": f"{_MAC} {_WEBKIT} Version/18.0 EdgiOS/143.0 Safari/605.1.15",
    "an Android phone": f"Mozilla/5.0 (Linux; Android 10; K) {_BLINK} Chrome/143.0.0.0 Mobile "
    "Safari/537.36",
    "Linux, or an Android tablet, desktop pages": f"Mozilla/5.0 (X11; Linux x86_64) {_BLINK} "
    "Chrome/143.0.0.0 Safari/537.36",
    "the phone app": "Genos/12 CFNetwork/3826.500.131 Darwin/24.5.0",
}


class ComputerTests(SimpleTestCase):
    def test_what_can_only_be_a_computer(self):
        for name, user_agent in COMPUTERS.items():
            with self.subTest(name):
                self.assertTrue(presence.is_computer(user_agent))

    def test_when_unsure_it_is_not_one(self):
        for name, user_agent in NOT_SURELY_COMPUTERS.items():
            with self.subTest(name):
                self.assertFalse(presence.is_computer(user_agent))
        self.assertFalse(presence.is_computer(None))


class PhoneQuietAtComputerTests(PhonePushBase):
    def setUp(self):
        super().setUp()
        cache.clear()
        self.addCleanup(cache.clear)
        self.authenticate(self.user)
        counted = mock.patch.object(webpush_dispatch, "app_badge_total", return_value=3)
        self.counted = counted.start()
        self.addCleanup(counted.stop)

    def beat(self, user_agent=CHROME_MAC, device_id="mac-1", surface="", **said):
        body = {"device_id": device_id, "surface": surface, **said}
        answer = self.client.post(BEAT, body, format="json", HTTP_USER_AGENT=user_agent)
        self.assertEqual(answer.status_code, 204)

    def leave(self, device_id="mac-1"):
        self.client.delete(BEAT, {"device_id": device_id}, format="json")

    def queue(self, **over):
        self.phones.clear()
        self.web.clear()
        given = dict(category="comments", title="t", body="", url="/", tag="x") | over
        if given["category"] == "inbox":
            given["tag"] = over.get("tag", "inbox:7")
        return webpush_dispatch._queue_push(recipient_id=self.user.id, **given)

    def notified(self):
        """How many of the sends to a phone show something."""
        return sum("alert" in json.loads(sent["payload"])["aps"] for sent in self.phones)

    def assertRings(self, **over):
        self.queue(**over)
        self.assertEqual(self.notified(), 1)

    def assertQuiet(self, **over):
        self.queue(**over)
        self.assertEqual(self.notified(), 0)

    # ── who silences it ──

    def test_a_computer_in_use_keeps_the_phone_quiet_with_no_push_permission(self):
        self.assertFalse(PushSubscription.objects.exists())
        self.assertRings()
        for user_agent in (CHROME_MAC, EDGE_WINDOWS, MAC_APP):
            with self.subTest(user_agent):
                self.beat(user_agent)
                self.assertQuiet()
                self.leave()
                self.assertRings()

    def test_every_kind_of_news_is_held_back(self):
        self.beat()
        for category in (
            "chats",
            "mention_chat",
            "mention_task",
            "thread_replies",
            "comments",
            "ai_app_task_created",
        ):
            with self.subTest(category):
                self.assertQuiet(category=category)
        self.phones.clear()
        self.push()
        self.assertEqual(self.notified(), 0)

    def test_an_inbox_item_is_held_back_only_when_the_computer_surely_shows_it(self):
        # The page lists the Inbox of the team it has open, and a person on one team has that one.
        self.beat()
        mine = {"category": "inbox", "team_id": self.team.team_id}
        self.assertQuiet(**mine)
        self.assertRings(category="inbox")
        other = TeamMaster.objects.create(
            team_name="Kiosk Works", team_email="kiosk@example.com", owner=self.user2
        )
        self.assertRings(category="inbox", team_id=other.team_id)
        TeamMembers.objects.create(team=other, attendee=self.user)
        self.assertRings(**mine)
        self.assertQuiet(category="comments", team_id=other.team_id)

    # ── the page says which team it has open (MIP-4122) ──

    def other_team(self, name="Kiosk Works", *, member=True):
        team = TeamMaster.objects.create(
            team_name=name, team_email=f"{uuid.uuid4()}@example.com", owner=self.user2
        )
        if member:
            TeamMembers.objects.create(team=team, attendee=self.user)
        return team.team_id

    def test_an_inbox_item_is_quiet_in_every_team_the_page_can_show(self):
        other, stranger = self.other_team(), self.other_team("Night Bakery", member=False)
        self.beat(team_id=str(self.team.team_id))
        self.assertQuiet(category="inbox", team_id=self.team.team_id)
        self.assertQuiet(category="inbox", team_id=other)
        # Its Inbox cannot be opened: a request that a team they are not on has refused.
        self.assertRings(category="inbox", team_id=stranger)
        self.assertRings(category="inbox")

    def test_activity_of_a_team_that_is_not_open_rings(self):
        other = self.other_team()
        self.beat(team_id=str(self.team.team_id))
        for category in ("mention_chat", "mention_task", "comments", "task_closed"):
            with self.subTest(category):
                self.assertQuiet(category=category, team_id=self.team.team_id)
                self.assertRings(category=category, team_id=other)
        # The page hears these from every team.
        for category in ("chats", "thread_replies"):
            with self.subTest(category):
                self.assertQuiet(category=category, team_id=other)

    def test_activity_of_every_team_is_quiet_when_the_page_shows_it(self):
        # MIP-4154. A page from before it says nothing: the test above.
        other, stranger = self.other_team(), self.other_team("Night Bakery", member=False)
        home = str(self.team.team_id)
        self.beat(team_id=home, all_teams=True)
        for category in ("mention_chat", "mention_task", "comments", "task_closed", "ai_app"):
            with self.subTest(category):
                self.assertQuiet(category=category, team_id=home)
                self.assertQuiet(category=category, team_id=other)
                # A click could not open that team, so the page shows nothing.
                self.assertRings(category=category, team_id=stranger)
        self.assertRings(category="todo_reminder", team_id=other, presence_scope="ignore")
        for said in (False, None, "true", 1):
            with self.subTest(said=said):
                self.beat(team_id=home, all_teams=said)
                self.assertRings(category="comments", team_id=other)

    def test_an_inbox_notice_with_no_item_behind_it_rings(self):
        # Such as "You are now the owner of ...": the page has nothing to show for it.
        team_id = self.team.team_id
        for said in ({}, {"team_id": str(team_id)}):
            with self.subTest(said):
                self.beat(**said)
                self.assertQuiet(category="inbox", team_id=team_id)
                self.assertRings(category="inbox", team_id=team_id, tag=f"inbox:{self.user.id}")

    def test_a_direct_chat_with_somebody_of_the_open_team_is_in_its_list(self):
        other = self.other_team()
        self.beat(team_id=str(self.team.team_id))
        stranger = CustomUser.objects.create_user(
            username="Ren", email="ren@example.com", password="pass-12345-word"
        )
        for kind, actor, rings in (
            (ChannelKind.DM, self.user2, False),
            (ChannelKind.DM, stranger, True),
            (ChannelKind.GM, self.user2, True),
        ):
            with self.subTest(kind=kind, actor=actor.username):
                message = Message(channel=Channel(team_id=other, kind=kind), sender=actor)
                self.queue(category="mention_chat", team_id=other, message=message, actor=actor)
                self.assertEqual(self.notified(), int(rings))

    def test_the_answer_of_an_ai_is_shown_whichever_team_is_open(self):
        self.beat(team_id=str(self.team.team_id))
        self.assertQuiet(category="agent_run_done", team_id=self.other_team())

    def test_the_team_follows_the_page(self):
        other = self.other_team()
        self.beat(team_id=str(self.team.team_id))
        self.beat(team_id=str(other))
        self.assertQuiet(category="comments", team_id=other)
        self.assertRings(category="comments", team_id=self.team.team_id)
        self.leave()
        self.assertRings(category="comments", team_id=other)

    def test_a_team_that_is_no_id_is_a_page_that_does_not_say(self):
        other = self.other_team()
        for said in ("nonsense", "", 7, None, ["x"]):
            with self.subTest(said):
                self.beat(team_id=said)
                self.assertQuiet(category="comments", team_id=other)
                self.assertRings(category="inbox", team_id=other)

    def test_a_beat_from_before_the_release_still_counts_and_can_be_left(self):
        cache.set(presence._computer_key(self.user.id), "mac-1", timeout=90)
        self.assertQuiet()
        self.leave()
        self.assertRings()

    # ── the page says that it is on a computer (MIP-4122) ──

    def test_a_page_that_says_it_is_a_computer_is_one(self):
        for name in ("Safari on a Mac or an iPad", "Linux, or an Android tablet, desktop pages"):
            with self.subTest(name):
                self.beat(NOT_SURELY_COMPUTERS[name], "pc-1", computer=True)
                self.assertQuiet()
                self.leave("pc-1")
                self.assertRings()

    def test_an_ipad_or_an_android_tablet_that_says_it_is_none_is_none(self):
        for user_agent in NOT_SURELY_COMPUTERS.values():
            for said in (False, None, "true", 1):
                with self.subTest(user_agent, said=said):
                    self.beat(user_agent, "other-1", computer=said)
                    self.assertRings()

    def test_a_windows_laptop_with_a_touch_screen_stays_a_computer(self):
        self.beat(EDGE_WINDOWS, "pc-1", computer=False)
        self.assertQuiet()

    def test_a_phone_or_an_ipad_in_use_does_not(self):
        for user_agent in NOT_SURELY_COMPUTERS.values():
            with self.subTest(user_agent):
                self.beat(user_agent, "other-1")
                self.assertRings()

    def test_a_safari_linked_to_the_mac_app_is_a_computer(self):
        self.beat(SAFARI_MAC_OR_IPAD, "safari-1")
        self.assertRings()
        self.user.ui_settings = {SETTING: {"safari-1": "app-1"}}
        self.user.save(update_fields=["ui_settings"])
        self.beat(SAFARI_MAC_OR_IPAD, "safari-1")
        self.assertQuiet()

    def test_a_browser_that_keeps_no_id_does_not(self):
        # It could never say that it was left.
        self.beat(device_id="")
        self.assertRings()

    def test_somebody_elses_computer_does_not(self):
        self.authenticate(self.user2)
        self.beat()
        self.assertRings()

    # ── what still comes ──

    def test_reminders_and_calls_come_as_always(self):
        AppPushDevice.objects.update(calls=True)
        self.beat()
        self.assertRings(category="todo_reminder", presence_scope="ignore")
        self.assertRings(category="huddle_ring", is_call=True)

    def test_a_huddle_started_in_a_group_is_no_call(self):
        # MIP-4179. It is marked `is_call` like every huddle push, and rings nobody.
        AppPushDevice.objects.update(calls=True)
        started = {"category": "huddle_start", "is_call": True, "card": {"silent": True}}
        self.assertRings(**started)
        self.beat(team_id=str(self.team.team_id))
        self.assertQuiet(**started, team_id=self.team.team_id)
        # Being called comes as before, also without a sound: the card that replaces a ring.
        self.assertRings(category="huddle_ring", is_call=True, card={"silent": True})
        self.leave()
        self.assertRings(**started)

    def test_a_huddle_started_in_another_team_is_shown_by_the_page_too(self):
        # The page hears every chat's huddle, as it hears its messages, whatever it says of itself.
        AppPushDevice.objects.update(calls=True)
        other = self.other_team()
        started = {"category": "huddle_start", "is_call": True, "team_id": other}
        for said in ({}, {"team_id": str(self.team.team_id)}):
            with self.subTest(said):
                self.beat(**said)
                self.assertQuiet(**started)

    def test_a_call_still_comes_on_the_call_screen(self):
        AppPushDevice.objects.update(calls=True, voip_token="cd" * 32)
        self.beat()
        ring = {
            "huddle_id": uuid.uuid4(),
            "channel_id": uuid.uuid4(),
            "name": "Aoi",
            "chat": "",
        }
        with mock.patch.object(webpush_dispatch, "send_ring", return_value=True) as rang:
            self.queue(category="huddle_ring", is_call=True, ring=ring)
        rang.assert_called_once()

    def test_the_computers_own_cards_are_not_touched(self):
        # A second browser that is not in use, an iPad's web app: as before.
        self.browser("https://fcm.googleapis.com/other", CHROME_MAC, "mac-2")
        self.browser("https://web.push.apple.com/ipad", SAFARI_MAC_OR_IPAD, "ipad-1")
        self.beat()
        self.assertTrue(self.queue())
        self.assertEqual(
            sorted(sent["endpoint"] for sent in self.web),
            ["https://fcm.googleapis.com/other", "https://web.push.apple.com/ipad"],
        )

    def test_the_web_app_on_an_iphone_follows_the_rule(self):
        AppPushDevice.objects.all().delete()
        self.browser("https://web.push.apple.com/abc", IPHONE, "pwa-1")
        self.beat()
        self.assertFalse(self.queue())
        self.assertEqual(self.web, [])
        self.assertTrue(self.queue(category="todo_reminder", presence_scope="ignore"))
        self.assertTrue(self.queue(category="huddle_ring", is_call=True))
        self.assertFalse(self.queue(category="huddle_start", is_call=True))
        self.leave()
        self.assertTrue(self.queue())
        self.assertEqual(len(self.web), 1)

    def test_a_phone_that_is_in_use_too_is_told(self):
        # The open app shows its own banner from it.
        self.beat()
        presence.mark_beat(self.user.id, "", "iphone-1")
        self.assertRings()

    # ── when it starts again ──

    def test_a_computer_that_went_away_without_a_word_is_forgotten(self):
        # A closed lid, a crash: the last beat holds for the presence lifetime and no longer.
        self.beat()
        with mock.patch("django.core.cache.backends.locmem.time.time") as now:
            now.return_value = 0
            self.beat()
            now.return_value = presence.PRESENCE_TTL_SECONDS - 1
            self.assertTrue(presence.is_computer_in_use(self.user.id))
            now.return_value = presence.PRESENCE_TTL_SECONDS + 1
            self.assertFalse(presence.is_computer_in_use(self.user.id))

    def test_a_sign_out_starts_the_phone_at_once(self):
        for ended in (
            lambda: push_registrations.end_session(self.user.id, "family-1"),
            lambda: push_registrations.end_all(self.user.id),
        ):
            self.beat()
            self.assertTrue(presence.is_computer_in_use(self.user.id))
            ended()
            self.assertFalse(presence.is_computer_in_use(self.user.id))

    def test_with_two_computers_leaving_the_first_changes_nothing(self):
        self.beat(CHROME_MAC, "mac-1")
        self.beat(EDGE_WINDOWS, "pc-1")
        self.leave("mac-1")
        self.assertQuiet()
        self.leave("pc-1")
        self.assertRings()

    def test_with_two_computers_the_next_beat_of_the_other_one_counts_again(self):
        self.beat(CHROME_MAC, "mac-1")
        self.beat(EDGE_WINDOWS, "pc-1")
        self.leave("pc-1")
        self.assertRings()
        self.beat(CHROME_MAC, "mac-1")
        self.assertQuiet()

    def test_a_cache_that_is_away_lets_the_phone_ring(self):
        self.beat()
        with mock.patch.object(presence.cache, "get", return_value=None):
            self.assertRings()

    # ── the number on the icon ──

    def test_the_icon_gets_its_number_and_nothing_else(self):
        self.beat()
        self.assertFalse(self.queue())
        (sent,) = self.phones
        self.assertEqual(json.loads(sent["payload"]), {"aps": {"badge": 3}})
        self.assertEqual(sent["collapse_id"], app_push_message.digest("number"))
        self.assertFalse(sent["urgent"])
        # One that comes late would bring back what was read since.
        self.assertEqual(sent["ttl"], 600)

    def test_no_number_when_it_cannot_be_counted(self):
        self.beat()
        self.counted.return_value = None
        self.queue()
        self.assertEqual(self.phones, [])

    def test_a_message_read_as_it_arrives_is_not_counted(self):
        self.beat(surface=f"channel:{uuid.UUID(int=7)}")
        self.push()
        self.assertEqual(self.phones, [])
        # A reply is read in its thread, not in the chat.
        self.push(self.message(root=uuid.UUID(int=9)))
        self.assertEqual(len(self.phones), 1)

    def test_a_number_that_fails_costs_no_other_card(self):
        self.browser("https://fcm.googleapis.com/other", CHROME_MAC, "mac-2")
        self.beat()
        self.counted.side_effect = RuntimeError
        self.assertTrue(self.queue())
        self.assertEqual(len(self.web), 1)
