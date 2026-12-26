"""MIP-3895: telling people about a huddle. The ring of a direct message, the quiet card elsewhere,
"Missed huddle", "Not now", and the missed list of the live endpoint.

Cards are read where they leave genos-api (`send_web_push`), so preferences, mutes and blocks are the
real ones.
"""

import time
import uuid
from datetime import timedelta
from types import SimpleNamespace
from unittest import mock

from django.test import override_settings
from django.utils import timezone

from origin.models.chat.huddle_models import Huddle, HuddleParticipant
from origin.models.chat.unified_models import ChannelKind, ChannelMember
from origin.models.common.content_report_models import UserBlock
from origin.models.common.notification_models import NotificationPreference, PushSubscription
from origin.services import huddle_notices, huddles, webpush_dispatch
from origin.tests.huddle_support import LIVE_URL, NOW, HuddleMixin, join_url, webhook
from origin.tests.test_base import BaseAPITestCase

VAPID = {"WEBPUSH_VAPID_PRIVATE_KEY": "private", "WEBPUSH_VAPID_PUBLIC_KEY": "public"}


def dismiss_url(huddle_id) -> str:
    return f"/api/v3/huddles/{huddle_id}/dismiss/"


class NoticeCase(HuddleMixin, BaseAPITestCase):
    def setUp(self):
        super().setUp()
        vapid = override_settings(**VAPID)
        vapid.enable()
        self.addCleanup(vapid.disable)
        self.cards = []
        for patcher in (
            mock.patch.object(webpush_dispatch, "send_web_push", side_effect=self._sent),
            mock.patch.object(
                webpush_dispatch._executor, "submit", side_effect=lambda fn, **k: fn(**k)
            ),
            mock.patch.object(huddles, "push_huddle_dismissed"),
        ):
            made = patcher.start()
            self.addCleanup(patcher.stop)
        self.pushed_dismissed = made
        self.dm = self.make_chat(self.user, self.user2, kind=ChannelKind.DM)
        self.subscribe(self.user)
        self.subscribe(self.user2)

    def _sent(self, **send):
        self.cards.append(send)

    def subscribe(self, person):
        PushSubscription.objects.create(
            user=person,
            endpoint=f"https://example.com/{uuid.uuid4()}",
            p256dh="p",
            auth="a",
            device_id=f"device-{person.pk}",
        )

    def committed(self, fn, *args, **kwargs):
        with self.captureOnCommitCallbacks(execute=True):
            return fn(*args, **kwargs)

    def start(self, person=None, chat=None):
        return self.committed(self.enter, person or self.user, chat or self.dm)

    def hang_up(self, row):
        return self.committed(self.leave, row, at=NOW + 20)

    def to(self, person):
        """The cards sent to this person's devices."""
        ids = set(PushSubscription.objects.filter(user=person).values_list("pk", flat=True))
        return [c for c in self.cards if c["subscription_id"] in ids]


class RingTests(NoticeCase):
    def test_a_direct_message_rings_the_other_person_only(self):
        row = self.start()
        self.assertEqual(self.to(self.user), [])
        (card,) = self.to(self.user2)
        payload = card["payload"]
        self.assertEqual(payload["title"], f"{self.user.username} is calling you")
        self.assertEqual(payload["tag"], f"huddle:{row.huddle_id}")
        self.assertEqual(payload["url"], f"/workspace/chat/dm/{self.dm.id}")
        self.assertEqual(
            payload["actions"],
            [{"action": "join", "title": "Join"}, {"action": "dismiss", "title": "Not now"}],
        )
        self.assertEqual(
            payload["huddle"], {"huddleId": str(row.huddle_id), "channelId": str(self.dm.id)}
        )
        self.assertIs(payload["requireInteraction"], True)
        self.assertNotIn("silent", payload)
        # A ring is useless late, and should wake the phone now.
        self.assertEqual((card["ttl"], card["urgency"]), (huddle_notices.RING_SECONDS, "high"))

    def on_phones(self, *phones, act=None):
        """What each of these phones of everybody is sent, while `act` runs."""
        sent = []
        with (
            mock.patch.object(webpush_dispatch, "apns_configured", return_value=True),
            mock.patch.object(
                webpush_dispatch.app_push_devices, "reachable", return_value=list(phones)
            ),
            mock.patch.object(
                webpush_dispatch,
                "_queue_app_pushes",
                side_effect=lambda told, **words: sent.append((told, words)),
            ),
        ):
            (act or self.start)()
        return sent

    def test_a_phone_that_has_calls_rings_and_an_older_app_is_not_told(self):
        new = SimpleNamespace(calls=True, device_id="phone-new")
        old = SimpleNamespace(calls=False, device_id="phone-old")
        ((told, words),) = self.on_phones(new, old)
        self.assertEqual(told, [new])
        self.assertEqual(words["title"], f"{self.user.username} is calling you")
        self.assertEqual(words["category"], "huddle_ring")
        self.assertEqual((words["silent"], words["ttl"]), (False, huddle_notices.RING_SECONDS))
        self.assertEqual(len(self.to(self.user2)), 1)

    def test_an_older_app_alone_changes_nothing(self):
        old = SimpleNamespace(calls=False, device_id="phone-old")
        self.assertEqual(self.on_phones(old), [])
        self.assertEqual(len(self.to(self.user2)), 1)

    def test_a_group_huddle_makes_no_sound_on_the_phone(self):
        phone = SimpleNamespace(calls=True, device_id="phone")
        ((_, words),) = self.on_phones(phone, act=lambda: self.start(chat=self.chat))
        self.assertEqual(words["category"], "huddle_start")
        self.assertIs(words["silent"], True)

    def test_the_phone_that_declines_is_not_told_about_it(self):
        row = self.start()
        mine = SimpleNamespace(calls=True, device_id="phone-mine")
        other = SimpleNamespace(calls=True, device_id="phone-other")

        def decline():
            huddle_notices.acted_on(row.huddle_id, self.user2.pk, "phone-mine")
            self.committed(huddle_notices.declined, row.huddle_id, self.user2.pk)

        ((told, words),) = self.on_phones(mine, other, act=decline)
        self.assertEqual(told, [other])
        self.assertEqual(words["body"], "Declined on another device")

    def test_apple_push_alone_is_enough(self):
        phone = SimpleNamespace(calls=True, device_id="phone")
        with (
            override_settings(WEBPUSH_VAPID_PRIVATE_KEY=""),
            mock.patch.object(huddle_notices, "apns_configured", return_value=True),
        ):
            self.assertEqual(len(self.on_phones(phone)), 1)

    def test_the_words_are_in_the_persons_own_language(self):
        self.user2.language = "ja"
        self.user2.save(update_fields=["language"])
        self.start()
        (card,) = self.to(self.user2)
        self.assertEqual(card["payload"]["title"], f"{self.user.username}さんから着信中")
        self.assertEqual([a["title"] for a in card["payload"]["actions"]], ["参加", "あとで"])

    def test_every_language_has_every_word(self):
        self.assertEqual(set(huddle_notices.WORDS), {"en", "ja", "zh", "es", "fr", "hi", "ar"})
        for words in huddle_notices.WORDS.values():
            self.assertEqual(set(words), set(huddle_notices.WORDS["en"]))

    def test_a_group_gets_one_quiet_card_and_no_ring(self):
        self.start(chat=self.chat)
        (card,) = self.to(self.user2)
        payload = card["payload"]
        self.assertEqual(payload["title"], f"{self.user.username} started a huddle")
        self.assertEqual(payload["body"], "secret plans")
        self.assertIs(payload["silent"], True)
        self.assertNotIn("requireInteraction", payload)
        self.assertEqual(payload["actions"], [{"action": "join", "title": "Join"}])
        self.assertNotIn("urgency", card)

    def test_somebody_coming_and_going_sends_no_second_card(self):
        self.start(chat=self.chat)
        third = self.make_user("third")
        ChannelMember.objects.create(channel=self.chat, user=third, role="member")
        self.committed(self.enter, third, self.chat)
        self.assertEqual(len(self.to(self.user2)), 1)

    def test_starting_again_at_once_does_not_ring_again(self):
        row = self.start()
        self.hang_up(row)
        self.committed(self.finish, row.huddle)
        self.cards.clear()
        self.start()
        self.assertEqual(self.to(self.user2), [])

    def test_a_muted_chat_is_not_pushed(self):
        NotificationPreference.objects.create(
            user=self.user2, muted_chats=[{"chat_type": 1, "chat_id": str(self.dm.id)}]
        )
        row = self.start()
        self.hang_up(row)
        self.assertEqual(self.to(self.user2), [])

    def test_paused_or_switched_off_is_not_pushed(self):
        for fields in (
            {"snooze_until": timezone.now() + timedelta(hours=1)},
            {"category_settings": {"huddle_ring": False}},
            {"enable_chats": False},
            {"push_enabled": False},
        ):
            with self.subTest(fields=list(fields)):
                NotificationPreference.objects.filter(user=self.user2).delete()
                NotificationPreference.objects.create(user=self.user2, **fields)
                self.cards.clear()
                huddle_notices.cache.clear()
                Huddle.objects.all().delete()
                self.start()
                self.assertEqual(self.to(self.user2), [])

    @override_settings(REPORT_AND_BLOCK_ENABLED=True)
    def test_somebody_i_block_cannot_ring_me(self):
        UserBlock.objects.create(blocker=self.user2, blocked=self.user)
        row = self.start()
        self.hang_up(row)
        self.assertEqual(self.to(self.user2), [])

    def test_without_any_push_nothing_is_scheduled(self):
        with override_settings(WEBPUSH_VAPID_PRIVATE_KEY=""):
            self.start()
        self.assertEqual(self.cards, [])


class AfterTheRingTests(NoticeCase):
    def test_the_caller_leaving_unanswered_leaves_a_missed_card_once(self):
        row = self.start()
        self.cards.clear()
        self.hang_up(row)
        (card,) = self.to(self.user2)
        self.assertEqual(card["payload"]["title"], f"Missed huddle from {self.user.username}")
        # The same tag, so it takes the ringing card's place.
        self.assertEqual(card["payload"]["tag"], f"huddle:{row.huddle_id}")
        self.assertIs(card["payload"]["silent"], True)
        self.assertEqual(card["payload"]["actions"], [])
        self.committed(self.finish, row.huddle)
        self.assertEqual(len(self.to(self.user2)), 1)
        self.assertEqual(self.to(self.user), [])

    def test_calling_again_before_the_room_closed_is_a_new_call(self):
        row = self.start()
        self.committed(self.as_user(self.user2).post, dismiss_url(row.huddle_id))
        self.hang_up(row)
        huddle_notices.cache.delete(f"huddle-told:{self.dm.id}:{self.user.id}")
        self.cards.clear()
        self.push.reset_mock()
        again = self.committed(self.enter, self.user, self.dm, sid="PA_second", at=NOW + 25)
        self.assertNotEqual(again.huddle_id, row.huddle_id)
        self.assertIsNotNone(Huddle.objects.get(pk=row.huddle_id).ended_at)
        self.assertEqual(self.push.call_args.args[0], huddles.STARTED)
        (card,) = self.to(self.user2)
        # After "Not now" it shows quietly (MIP-3953).
        self.assertEqual(card["payload"]["title"], f"{self.user.username} started a huddle")
        self.assertIs(card["payload"]["silent"], True)
        # "Not now" was about the call before.
        self.assertEqual(self.as_user(self.user2).get(LIVE_URL).json()["dismissed"], [])
        self.cards.clear()
        self.committed(self.leave, again, sid="PA_second", joined=NOW + 25, at=NOW + 50)
        (card,) = self.to(self.user2)
        self.assertEqual(card["payload"]["title"], f"Missed huddle from {self.user.username}")

    def test_a_dropped_connection_that_comes_back_calls_nobody(self):
        row = self.start()
        self.committed(self.as_user(self.user2).post, dismiss_url(row.huddle_id))
        self.hang_up(row)
        huddle_notices.cache.delete(f"huddle-told:{self.dm.id}:{self.user.id}")
        self.cards.clear()
        self.push.reset_mock()
        hook = webhook("participant_joined", row.huddle, row, sid="PA_back", joined=NOW + 25)
        self.committed(self.post_hook, hook)
        self.assertEqual(self.push.call_args.args[0], huddles.UPDATED)
        self.assertEqual(self.cards, [])
        live = self.as_user(self.user2).get(LIVE_URL).json()
        self.assertEqual(live["dismissed"], [str(row.huddle_id)])

    def test_a_call_i_left_is_not_one_i_missed(self):
        row = self.start()
        answer = self.committed(self.enter, self.user2, self.dm, at=NOW + 5)
        self.committed(self.leave, answer, joined=NOW + 5, at=NOW + 40)
        self.assertEqual(
            self.as_user(self.user2).get(LIVE_URL).json()["dismissed"], [str(row.huddle_id)]
        )

    def test_the_device_that_declines_gets_no_card_about_it(self):
        row = self.start()
        mine = PushSubscription.objects.get(user=self.user2).device_id
        self.cards.clear()
        self.committed(
            self.as_user(self.user2).post,
            dismiss_url(row.huddle_id),
            {"deviceId": mine},
            format="json",
        )
        self.assertEqual(self.cards, [])

    def test_the_device_that_answers_gets_no_card_about_it(self):
        row = self.start()
        mine = PushSubscription.objects.get(user=self.user2).device_id
        self.cards.clear()
        url = join_url(self.dm.id)
        answer = self.committed(
            self.as_user(self.user2).post, url, {"deviceId": mine}, format="json"
        )
        theirs = HuddleParticipant.objects.get(pk=answer.json()["participantId"])
        hook = webhook("participant_joined", row.huddle, theirs, sid="PA_in", joined=NOW + 5)
        self.committed(self.post_hook, hook)
        self.assertEqual(self.cards, [])

    def test_coming_back_into_a_group_is_no_second_start(self):
        row = self.start(chat=self.chat)
        self.hang_up(row)
        self.push.reset_mock()
        self.cards.clear()
        self.committed(self.enter, self.user, self.chat, sid="PA_second", at=NOW + 25)
        self.assertEqual(self.push.call_args.args[0], huddles.UPDATED)
        self.assertEqual(self.cards, [])

    def test_a_group_huddle_is_never_missed(self):
        row = self.start(chat=self.chat)
        self.cards.clear()
        self.hang_up(row)
        self.assertEqual(self.cards, [])

    def test_answering_replaces_the_ring_and_nothing_is_missed(self):
        row = self.start()
        self.cards.clear()
        answer = self.committed(self.enter, self.user2, self.dm, at=NOW + 5)
        (card,) = self.to(self.user2)
        self.assertEqual(card["payload"]["title"], f"Huddle with {self.user.username}")
        self.assertEqual(card["payload"]["body"], "Answered on another device")
        self.assertIs(card["payload"]["silent"], True)
        self.cards.clear()
        self.committed(self.leave, answer, joined=NOW + 5, at=NOW + 30)
        self.hang_up(row)
        self.assertEqual(self.cards, [])


class DismissTests(NoticeCase):
    def test_not_now_stops_the_other_devices_and_hides_the_huddle(self):
        row = self.start()
        self.cards.clear()
        answer = self.committed(self.as_user(self.user2).post, dismiss_url(row.huddle_id))
        self.assertEqual(answer.status_code, 204)
        self.pushed_dismissed.assert_called_once_with(self.user2.id, row.huddle_id)
        (card,) = self.to(self.user2)
        self.assertEqual(card["payload"]["body"], "Declined on another device")
        live = self.as_user(self.user2).get(LIVE_URL).json()
        self.assertEqual(live["dismissed"], [str(row.huddle_id)])
        self.assertEqual(self.as_user(self.user).get(LIVE_URL).json()["dismissed"], [])
        # Declined is not missed, neither as a card nor in the list.
        self.cards.clear()
        self.hang_up(row)
        self.committed(self.finish, row.huddle)
        self.assertEqual(self.cards, [])
        self.assertEqual(self.as_user(self.user2).get(LIVE_URL).json()["missed"], [])

    def test_only_the_chats_people_may(self):
        row = self.start()
        outsider = self.make_user("outsider")
        for huddle_id in (row.huddle_id, uuid.uuid4()):
            answer = self.as_user(outsider).post(dismiss_url(huddle_id))
            self.assertEqual(answer.status_code, 404)
        with override_settings(HUDDLES_ENABLED=False):
            answer = self.as_user(self.user2).post(dismiss_url(row.huddle_id))
            self.assertEqual(answer.status_code, 404)
        self.pushed_dismissed.assert_not_called()


class MissedListTests(HuddleMixin, BaseAPITestCase):
    def setUp(self):
        super().setUp()
        self.dm = self.make_chat(self.user, self.user2, kind=ChannelKind.DM)

    def call(self, chat=None, *, answered=False, ago=timedelta(minutes=10)):
        start = int(time.time() - ago.total_seconds())
        row = self.enter(self.user, chat or self.dm, at=start)
        if answered:
            other = self.enter(self.user2, chat or self.dm, at=start + 2)
            self.leave(other, joined=start + 2, at=start + 30)
        self.leave(row, joined=start, at=start + 40)
        self.finish(row.huddle, at=start + 50)
        return row

    def missed(self, person=None):
        return self.as_user(person or self.user2).get(LIVE_URL).json()["missed"]

    def test_it_is_listed_as_soon_as_everybody_left(self):
        row = self.enter(self.user, self.dm)
        self.leave(row, at=NOW + 40)
        self.assertIsNone(Huddle.objects.get(pk=row.huddle_id).ended_at)
        missed = self.as_user(self.user2).get(LIVE_URL).json()["missed"]
        self.assertEqual([m["huddleId"] for m in missed], [str(row.huddle_id)])

    def test_an_unanswered_direct_message_is_listed_for_the_other_person(self):
        row = self.call()
        (entry,) = self.missed()
        self.assertEqual(
            {k: entry[k] for k in ("huddleId", "channelId", "callerId")},
            {
                "huddleId": str(row.huddle_id),
                "channelId": str(self.dm.id),
                "callerId": str(self.user.id),
            },
        )
        self.assertTrue(entry["endedAt"])
        self.assertEqual(self.missed(self.user), [])

    def test_answered_group_old_and_running_ones_are_not(self):
        self.call(answered=True)
        self.call(chat=self.chat)
        self.call(ago=timedelta(hours=25))
        running = self.make_chat(self.user, self.user2, kind=ChannelKind.DM)
        self.enter(self.user, running)
        self.assertEqual(self.missed(), [])

    def test_a_later_call_in_the_chat_takes_the_missed_ones_place(self):
        self.call(ago=timedelta(minutes=40))
        newest = self.call(ago=timedelta(minutes=20))
        self.assertEqual([m["huddleId"] for m in self.missed()], [str(newest.huddle_id)])
        # Closing its notice brings no earlier one forward.
        self.as_user(self.user2).post(dismiss_url(newest.huddle_id))
        self.assertEqual(self.missed(), [])

    def test_a_later_answered_call_leaves_nothing_missed(self):
        self.call(ago=timedelta(minutes=40))
        self.call(answered=True, ago=timedelta(minutes=20))
        self.assertEqual(self.missed(), [])

    def test_at_most_five_newest_first(self):
        chats = [self.make_chat(self.user, self.user2, kind=ChannelKind.DM) for _ in range(7)]
        rows = [self.call(chat, ago=timedelta(minutes=60 - n)) for n, chat in enumerate(chats)]
        self.assertEqual(
            [m["huddleId"] for m in self.missed()],
            [str(r.huddle_id) for r in reversed(rows)][: huddles.MISSED_LIMIT],
        )

    @override_settings(REPORT_AND_BLOCK_ENABLED=True)
    def test_not_from_somebody_i_block(self):
        self.call()
        UserBlock.objects.create(blocker=self.user2, blocked=self.user)
        self.assertEqual(self.missed(), [])

    def test_a_live_huddle_says_how_old_it_is(self):
        self.enter(self.user, self.dm, at=int(time.time()) - 12)
        (huddle,) = self.as_user(self.user2).get(LIVE_URL).json()["huddles"]
        self.assertTrue(12 <= huddle["ageSeconds"] <= 60, huddle["ageSeconds"])


class SenderTests(BaseAPITestCase):
    def test_a_ring_is_held_briefly_and_sent_urgently(self):
        from origin.services import webpush_sender  # noqa: PLC0415

        with (
            override_settings(**VAPID),
            mock.patch("pywebpush.webpush") as webpush,
        ):
            webpush_sender.send_web_push(
                subscription_id=1,
                endpoint="https://fcm.googleapis.com/fcm/send/x",
                p256dh="p",
                auth="a",
                payload={"title": "t", "tag": "huddle:1"},
                ttl=30,
                urgency="high",
            )
        sent = webpush.call_args.kwargs
        self.assertEqual(sent["ttl"], 30)
        self.assertEqual(sent["headers"]["Urgency"], "high")
        self.assertIn("Topic", sent["headers"])
