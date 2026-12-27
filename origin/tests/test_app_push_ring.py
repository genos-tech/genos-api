"""MIP-4046: a direct call on the phone's own call screen. Who gets it, what Apple is handed, and what
the phone is told when it asks.

The calls are real ones (`HuddleMixin`); Apple is asked by `apns_sender._post`, which is replaced.
"""

import base64
import json
import uuid
from datetime import timedelta
from unittest import mock

import httpx
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from django.core import signing
from django.core.cache import cache
from django.test import SimpleTestCase, override_settings
from django.utils import timezone
from rest_framework.test import APIClient

from origin.models.common.app_session_models import AppSession
from origin.models.common.notification_models import AppPushDevice, NotificationPreference
from origin.services import (
    apns_sender,
    app_push_message,
    huddle_notices,
    huddle_ring,
    presence,
    push_rings,
    webpush_dispatch,
)
from origin.tests.huddle_support import NOW
from origin.tests.test_app_push import (
    CONFIGURED,
    PHONE_KEY,
    PUSH,
    TOKEN,
    _AppBase,
    in_the_clear,
    opened,
)
from origin.tests.test_huddle_notices import NoticeCase, dismiss_url

RING = "/api/v2/app/push/ring/"
CALLS = "ef" * 32


def ring_of(payload: bytes) -> dict:
    raw = base64.b64decode(json.loads(payload)["genos"]["sealed"])
    key = AESGCM(base64.b64decode(PHONE_KEY))
    return json.loads(key.decrypt(raw[:12], raw[12:], b"genos.ring.v1"))


class RingSealTests(SimpleTestCase):
    # genos-mobile's Swift test opens this same sample: change both together.
    SAMPLE = "AAECAwQFBgcICQoLPCC4eqiA4CGvAPjikb0ZA+K95hbcWTwUWRPHvz+BqB/puCbeg+N67RDAE4iqvQoIjGwFvDnlwvcN8Rp9NdeU28cR/x7gtAtXemXJXI22b9Bcu/lAWkEwAJyT8KkU0oOv/pxphZMn+X+zJF+GelgVHY0CT5KF8xa3f5xmqbaDW2iNMzeklvvpJnqNapsf9TutRJ+QRVRy9mXvN4kD1bWEwabzrnbemf0bilu8zu2tstmqq+cb7Z1AkVe88aNFoIKVJS29mC/x9LlWJaDEgGO4qZEfiwUHZtWDS+XyrjJl7JsvT/bS3SfaPW8HlGXDo94aJVwKjw=="
    CONTENT = {
        "name": "Aoi Tanaka",
        "chat": "設計",
        "huddle": "0b5e1c3a-2f0d-4a57-9d3e-6f1c2b9a8d10",
        "channel": "5d0c7f1e-8a42-4b7e-9f63-2c1d4e5f6a7b",
        "url": "/workspace/chat/gm/5d0c7f1e-8a42-4b7e-9f63-2c1d4e5f6a7b",
        "pass": "a-pass:for:this-call",
    }

    def test_the_format_is_the_one_the_phone_opens(self):
        sealed = app_push_message.seal(
            PHONE_KEY,
            self.CONTENT,
            nonce=bytes(range(12)),
            context=app_push_message.RING_CONTEXT,
        )
        self.assertEqual(sealed, self.SAMPLE)

    def test_the_longest_one_fits_what_apple_takes(self):
        payload = app_push_message.compose_ring(
            key_b64=PHONE_KEY,
            name="漢" * 500,
            chat="漢" * 500,
            huddle_id=uuid.uuid4(),
            channel_id=uuid.uuid4(),
            url="/" + "x" * 299,
            call_pass="p" * 200,
        )
        self.assertLess(len(payload), 4096)


@override_settings(**CONFIGURED)
class PhoneRingCase(NoticeCase):
    def setUp(self):
        super().setUp()
        self.asked_apple = []
        self.answers = {}
        for target, name, value in (
            (apns_sender, "_post", self._apple),
            (apns_sender, "close_old_connections", lambda: None),
            (webpush_dispatch._app_executor, "submit", lambda fn, **k: fn(**k)),
        ):
            patcher = mock.patch.object(target, name, side_effect=value)
            patcher.start()
            self.addCleanup(patcher.stop)
        self.phone = self.make_phone(self.user2)

    def _apple(self, url, headers, payload):
        kind = headers["apns-push-type"]
        self.asked_apple.append((kind, url, headers, payload))
        status, reason = self.answers.get(kind, (200, None))
        return httpx.Response(status, json={"reason": reason} if reason else None)

    def make_phone(self, person, **over):
        now = timezone.now()
        session = AppSession.objects.create(
            user=person,
            client_id="iphone",
            token_version=person.token_version,
            password_stamp="",
            ts_authenticated_at=now,
            held_hash=uuid.uuid4().hex,
            ts_created_at=now,
            ts_renewed_at=now,
            expires_at=now + timedelta(days=30),
        )
        fields = {
            "token": TOKEN,
            "environment": "production",
            "topic": "dev.genosai.app",
            "key": PHONE_KEY,
            "device_id": "phone",
            "calls": True,
            "voip_token": CALLS,
        }
        return AppPushDevice.objects.create(user=person, session=session, **{**fields, **over})

    def kinds(self):
        return [kind for kind, *_ in self.asked_apple]

    def sent(self, kind):
        (found,) = [payload for k, _, _, payload in self.asked_apple if k == kind]
        return found

    def ask(self, given, **body):
        response = APIClient().post(RING, {"pass": given, **body}, format="json")
        self.assertEqual(response.status_code, 200, response.content)
        return response.json()["state"]


class WhoRingsTests(PhoneRingCase):
    def test_a_direct_call_comes_on_the_call_screen_first(self):
        row = self.start()
        self.assertEqual(self.kinds(), ["voip", "alert"])
        _, url, headers, payload = self.asked_apple[0]
        self.assertTrue(url.endswith(f"/3/device/{CALLS}"))
        self.assertEqual(headers["apns-topic"], "dev.genosai.app.voip")
        self.assertEqual(headers["apns-priority"], "10")
        self.assertNotIn("apns-collapse-id", headers)
        left = int(headers["apns-expiration"]) - timezone.now().timestamp()
        self.assertLessEqual(left, apns_sender.RING_TTL_SECONDS)
        said = ring_of(payload)
        self.assertTrue(said.pop("pass"))
        self.assertEqual(
            said,
            {
                "name": self.user.username,
                "chat": "",
                "huddle": str(row.huddle_id),
                "channel": str(self.dm.id),
                "url": f"/workspace/chat/dm/{self.dm.id}",
            },
        )

    def test_apple_reads_only_that_it_is_a_call(self):
        self.start()
        self.assertEqual(in_the_clear(self.sent("voip")), '{"aps": {}, "genos": {"v": 1}}')

    def test_its_notification_then_only_waits_in_the_list(self):
        self.start()
        aps = json.loads(self.sent("alert"))["aps"]
        self.assertNotIn("sound", aps)
        self.assertEqual(aps["interruption-level"], "passive")
        self.assertEqual(
            opened(self.sent("alert"))["title"], f"{self.user.username} is calling you"
        )

    def assert_told_with_sound(self, kinds=("alert",)):
        self.assertEqual(self.kinds(), list(kinds))
        aps = json.loads(self.sent("alert"))["aps"]
        self.assertEqual(aps["sound"], "default")
        self.assertNotIn("interruption-level", aps)

    def test_a_phone_without_it_is_told_as_before(self):
        AppPushDevice.objects.update(voip_token="")
        self.start()
        self.assert_told_with_sound()

    def test_one_whose_app_is_in_front_has_the_apps_own_card(self):
        presence.mark_beat(self.user2.id, None, "phone")
        self.start()
        self.assert_told_with_sound()

    def test_somebody_who_is_in_a_call_is_not_talked_over(self):
        self.start(person=self.user2, chat=self.make_chat(self.user2, self.make_user("third")))
        self.asked_apple.clear()
        self.start()
        self.assert_told_with_sound()

    def test_when_apple_does_not_take_the_call_the_notification_rings(self):
        self.answers["voip"] = (500, None)
        self.start()
        self.assert_told_with_sound(kinds=("voip", "alert"))
        self.phone.refresh_from_db()
        self.assertEqual(self.phone.voip_token, CALLS)

    def test_a_call_token_apple_refuses_is_forgotten_and_the_phone_stays(self):
        for answer in ((410, "Unregistered"), (400, "BadDeviceToken")):
            AppPushDevice.objects.update(voip_token=CALLS)
            self.answers["voip"] = answer
            apns_sender.send_ring(
                device_pk=self.phone.pk,
                voip_token=CALLS,
                environment="production",
                topic="dev.genosai.app",
                payload=b"{}",
            )
            self.phone.refresh_from_db()
            self.assertEqual((self.phone.voip_token, self.phone.is_active), ("", True))

    def test_what_is_not_a_ring_never_comes_on_the_call_screen(self):
        group = self.start(chat=self.chat)  # a group: one quiet card
        self.assertEqual(self.kinds(), ["alert"])
        # Out of it first: of two calls begun in the same second either one may be dropped.
        self.hang_up(group)
        row = self.start()
        self.asked_apple.clear()
        self.hang_up(row)  # missed
        self.assertEqual(self.kinds(), ["alert"])

    def test_what_the_person_switched_off_holds_here_too(self):
        NotificationPreference.objects.create(
            user=self.user2, category_settings={"huddle_ring": False}
        )
        self.start()
        self.assertEqual(self.asked_apple, [])

    def test_a_repeated_call_is_quiet(self):
        with mock.patch.object(huddle_notices.huddle_quiet, "is_quiet", return_value=True):
            self.start()
        self.assertEqual(self.kinds(), ["alert"])
        self.assertNotIn("sound", json.loads(self.sent("alert"))["aps"])

    def test_somebody_rung_into_a_group_call_reads_the_chat(self):
        row = self.start(chat=self.chat)
        self.asked_apple.clear()
        self.committed(huddle_ring.ring, row.huddle, self.user.id, str(self.user2.id))
        self.assertEqual(self.kinds(), ["voip", "alert"])
        self.assertEqual(ring_of(self.sent("voip"))["chat"], "secret plans")


class WhatBecameOfItTests(PhoneRingCase):
    def setUp(self):
        super().setUp()
        self.row = self.start()
        self.given = ring_of(self.sent("voip"))["pass"]

    def test_it_rings_while_somebody_waits(self):
        self.assertEqual(self.ask(self.given), "rings")

    def test_asking_costs_few_queries(self):
        self.ask(self.given)
        with self.assertNumQueries(4):
            push_rings.state(self.given)

    def test_the_caller_gave_up(self):
        self.hang_up(self.row)
        self.assertEqual(self.ask(self.given), "over")

    def test_answered_on_another_device(self):
        self.committed(self.enter, self.user2, self.dm, at=NOW + 5)
        self.assertEqual(self.ask(self.given), "answered")

    def test_declined_on_another_device(self):
        self.committed(self.as_user(self.user2).post, dismiss_url(self.row.huddle_id))
        self.assertEqual(self.ask(self.given), "declined")

    def test_declining_here_tells_the_persons_other_devices_and_not_this_one(self):
        self.asked_apple.clear()
        self.cards.clear()
        self.assertEqual(self.committed(self.ask, self.given, decline=True), "declined")
        self.pushed_dismissed.assert_called_once()
        self.assertEqual(self.asked_apple, [])
        (card,) = self.to(self.user2)
        self.assertEqual(card["payload"]["body"], "Declined on another device")
        self.assertEqual(self.ask(self.given), "declined")

    def test_a_call_that_is_over_cannot_be_declined_into_anything(self):
        AppPushDevice.objects.all().delete()
        self.assertEqual(self.ask(self.given, decline=True), "over")
        self.pushed_dismissed.assert_not_called()

    def test_only_true_declines(self):
        self.ask(self.given, decline="true")
        self.pushed_dismissed.assert_not_called()

    def test_a_pass_ends_with_the_sign_in(self):
        self.phone.session.delete()
        self.assertEqual(self.ask(self.given), "over")

    def test_a_pass_ends_soon(self):
        later = signing.time.time() + push_rings.PASS_SECONDS + 1
        with mock.patch.object(signing.time, "time", return_value=later):
            self.assertEqual(push_rings.state(self.given), "over")

    def test_somebody_who_left_the_chat_is_told_nothing(self):
        self.dm.members.filter(user=self.user2).delete()
        self.assertEqual(self.ask(self.given), "over")

    def test_what_is_no_pass_is_over(self):
        for given in (None, "", 5, [], {}, "x:y:z", self.given[:-1], signing.dumps({"d": "x"})):
            self.assertEqual(self.ask(given), "over", given)
        # A pass of another kind opens nothing here.
        other = signing.dumps(
            {"d": self.phone.pk.hex, "h": self.row.huddle_id.hex}, salt="app-push-reply"
        )
        self.assertEqual(self.ask(other), "over")

    def test_while_huddles_are_off_nothing_rings(self):
        with override_settings(HUDDLES_ENABLED=False):
            self.assertEqual(self.ask(self.given), "over")


@override_settings(APP_SESSION_ENABLED=True, **CONFIGURED)
class CallTokenTests(_AppBase):
    def test_an_app_gives_its_call_token_and_takes_it_back(self):
        client = self.register(voip_token=CALLS)
        self.assertEqual(AppPushDevice.objects.get().voip_token, CALLS)
        # An older app, or a build without calls, says nothing of it.
        self.register(client)
        self.assertEqual(AppPushDevice.objects.get().voip_token, "")

    def test_what_is_no_token_is_refused(self):
        client, _ = self.sign_in()
        for bad in ("xyz", "ab", "AB" * 32, "ab" * 101):
            answer = client.post(
                PUSH,
                {
                    "token": TOKEN,
                    "environment": "production",
                    "bundle_id": "dev.genosai.app",
                    "key": PHONE_KEY,
                    "voip_token": bad,
                },
                format="json",
            )
            self.assertEqual(answer.status_code, 400, bad)

    def test_a_phone_that_changed_hands_rings_for_the_new_person_only(self):
        self.register(voip_token=CALLS)
        self.register(
            self.sign_in("other@example.com", "otherpass123")[0], token="cd" * 32, voip_token=CALLS
        )
        self.assertEqual(
            {d.user_id: d.voip_token for d in AppPushDevice.objects.all()},
            {self.user.id: "", self.user2.id: CALLS},
        )

    def tearDown(self):
        cache.clear()
        super().tearDown()
