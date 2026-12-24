"""What a push asks of the push service for a device that is away (MIP-3667): how long to hold the
message, and which waiting message it replaces. Checked on the headers that leave this process."""

import base64
import os
import re
from unittest import mock

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ec
from django.test import override_settings

from origin.services import webpush_sender
from origin.tests.test_base import BaseAPITestCase

ENDPOINT = "https://fcm.googleapis.com/fcm/send/abc"


def _b64(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode()


def _public_point(key) -> str:
    return _b64(
        key.public_key().public_bytes(
            serialization.Encoding.X962, serialization.PublicFormat.UncompressedPoint
        )
    )


_SERVER_KEY = ec.generate_private_key(ec.SECP256R1())
_DEVICE_KEY = ec.generate_private_key(ec.SECP256R1())


@override_settings(
    WEBPUSH_VAPID_PRIVATE_KEY=_b64(_SERVER_KEY.private_numbers().private_value.to_bytes(32, "big")),
    WEBPUSH_VAPID_PUBLIC_KEY=_public_point(_SERVER_KEY),
    WEBPUSH_VAPID_ADMIN_EMAIL="push@example.com",
)
class PushLifetimeTests(BaseAPITestCase):
    def headers(self, payload):
        """The headers of the one request `send_web_push` makes for `payload`."""
        with (
            mock.patch.object(
                webpush_sender.requests.Session,
                "post",
                return_value=mock.Mock(status_code=201, text=""),
            ) as post,
            # The sender closes its thread's connection; here that is the test's.
            mock.patch.object(webpush_sender, "close_old_connections"),
        ):
            webpush_sender.send_web_push(
                subscription_id=1,
                endpoint=ENDPOINT,
                p256dh=_public_point(_DEVICE_KEY),
                auth=_b64(os.urandom(16)),
                payload=payload,
            )
        post.assert_called_once()
        return {k.lower(): v for k, v in post.call_args.kwargs["headers"].items()}

    def test_a_push_waits_a_day_for_a_device_that_is_away(self):
        self.assertEqual(self.headers({"title": "t", "tag": "chats:1"})["ttl"], "86400")

    def test_a_waiting_push_is_replaced_by_the_next_one_of_its_tag(self):
        first = self.headers({"title": "one", "tag": "chats:1"})["topic"]
        self.assertEqual(self.headers({"title": "two", "tag": "chats:1"})["topic"], first)
        self.assertNotEqual(self.headers({"title": "one", "tag": "chats:2"})["topic"], first)

    def test_the_topic_is_one_every_push_service_takes(self):
        # At most 32 characters of the URL-safe base64 alphabet, and nothing of the tag itself.
        topic = self.headers({"title": "t", "tag": "mention_chat:" + "0f" * 40})["topic"]
        self.assertRegex(topic, re.compile(r"^[A-Za-z0-9_-]{32}$"))
        self.assertNotIn("mention", topic)

    def test_a_push_without_a_tag_replaces_nothing(self):
        self.assertNotIn("topic", self.headers({"title": "t"}))
