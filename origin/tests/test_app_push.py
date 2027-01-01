"""Apple push for the phone app (MIP-3487): who is registered, what Apple is handed, and when.

Nothing here talks to Apple. `ApnsOverHttp2Tests` runs a small HTTP/2 server with TLS on this
machine, so the real client, its protocol and its provider token are what is tested; the rest
answers from a mock transport.
"""

import base64
import json
import socket
import ssl
import tempfile
import threading
import uuid
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest import mock

import h2.config
import h2.connection
import h2.events
import httpx
import jwt
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.x509.oid import NameOID
from django.conf import settings
from django.core.cache import cache
from django.test import SimpleTestCase, override_settings
from django.utils import timezone
from rest_framework.test import APIClient

from origin.models.chat.unified_models import ActivityType, ChannelKind
from origin.models.common.app_session_models import AppSession
from origin.models.common.notification_models import (
    AppPushDevice,
    NotificationPreference,
    PushSubscription,
)
from origin.models.common.team_models import TeamMaster, TeamMembers
from origin.services import (
    apns_sender,
    app_push_devices,
    app_push_message,
    presence,
    webpush_dispatch,
)
from origin.services.account_deletion import delete_account
from origin.services.credential_revocation import end_all_credentials
from origin.services.session_tokens import end_other_sessions
from origin.services.v3_activity import (
    SURFACE_PERSONAL_NOTE,
    SURFACE_TASK_BODY,
    SURFACE_TASK_NOTE,
)
from origin.tests.test_base import BaseAPITestCase

PUSH = "/api/v2/app/push/"
SIGN_IN = "/api/v2/app/session/password/"
END = "/api/v2/app/session/end/"
PASSWORD = "testpass123"
LOCMEM = {"default": {"BACKEND": "django.core.cache.backends.locmem.LocMemCache"}}


def _pem(key) -> str:
    return key.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption(),
    ).decode()


# Made for this test run: no key of anybody's is in the repository.
SIGNING_KEY = ec.generate_private_key(ec.SECP256R1())
CONFIGURED = dict(
    APNS_PRIVATE_KEY=_pem(SIGNING_KEY), APNS_KEY_ID="KEY1234567", APNS_TEAM_ID="TEAM123456"
)
NOT_CONFIGURED = dict(APNS_PRIVATE_KEY="", APNS_KEY_ID="", APNS_TEAM_ID="")

PHONE_KEY = base64.b64encode(bytes(range(32))).decode()
TOKEN = "ab" * 32


def opened(payload: bytes | dict, key: str = PHONE_KEY) -> dict:
    """What the phone reads from a payload."""
    if not isinstance(payload, dict):
        payload = json.loads(payload)
    raw = base64.b64decode(payload["genos"]["sealed"])
    plain = AESGCM(base64.b64decode(key)).decrypt(raw[:12], raw[12:], b"genos.push.v1")
    return json.loads(plain)


def in_the_clear(payload: bytes) -> str:
    """A payload without its sealed part: what Apple can read. The sealed part is random letters,
    which now and then spell a short word that a test looks for."""
    data = json.loads(payload)
    del data["genos"]["sealed"]
    return json.dumps(data, ensure_ascii=False)


def registration(**over) -> dict:
    return {
        "token": TOKEN,
        "environment": "production",
        "bundle_id": "dev.genosai.app",
        "key": PHONE_KEY,
        "device_id": "iphone-1",
        "language": "en",
        **over,
    }


class SealTests(SimpleTestCase):
    # genos-mobile's Swift test opens this same sample: change both together.
    SAMPLE = (
        "AAECAwQFBgcICQoLPCCicrGJpzm3Y9bk2MkRA6M+L5kY09deFEWW8H8dacZtdYzGjSm6NZwM98+kpUpXiiBCt3gw"
        "O1TZAI/6mU0TZ2PfR9s2Qa6CnttJ73RsjmkJvy/79IDS4x5/Fy/5V1oMTxvYYkfAb/kfhd0zw5qd4JhLQN6RqQeg"
        "b9AgovCNHX7aMWXp17+qJyeGJY4NuHmnB5fQVBgj9XroctwWz+XE1/ek+zjfmf0dlQHkm+fkt4u/4uhB6t8W2wqt"
        "ueVL59Sbcjj52CH/oqxWO/HcmHS9tIJJnkdYLYKQRaO38yN/6td6ReKcyxJgFDZz3T3TJx1myrHEZ7yte3Dl/8G+"
        "HWhGNS6JWw=="
    )
    CONTENT = {
        "title": "Aoi in 設計",
        "subtitle": "設計",
        "body": "明日の打ち合わせ、15時からでいいですか？",
        "url": "/workspace/chat/gm/0b5e1c3a-2f0d-4a57-9d3e-6f1c2b9a8d10",
        "category": "chats",
        "team": "5d0c7f1e-8a42-4b7e-9f63-2c1d4e5f6a7b",
    }

    # The same for the fields the picture is picked by (MIP-4010), also opened by the Swift test.
    PICTURE_SAMPLE = (
        "AAECAwQFBgcICQoLPCCicrGJpzm3Y9bk2MkVCO2i7lueHjtcQQiQpzFLc8djZMeIw6QwolaGU8/q6ExBzGNCvG8w"
        "OljcFqH6mmoWb1ffR/4wUKKCnfNJ73Zsj2PXNlZAWkEmGpHfpO5Xh9b/oIsph8ck53n2fUqdLxgOT9hSB5qA9kS3"
        "f5lnqa/SDzuMfzmih7LmZW7QK5Nf4y36UsXTFxkz8Cv4Oo8YiKvL1LH6+3udlqMQ+AC1m6uiqpnqpqUAsYlE2FS5"
        "8KRE95rLcn/o1zm74Kwab7DUi2zq5tQfzxMEZIqXQKW462Mp/4phGfbMikF2QTdllCrReA40y+ebT6xNOahroVBP"
        "WZeOMCey6Le7dQ=="
    )
    PICTURE_CONTENT = {
        "title": "Aoi mentioned you",
        "subtitle": "",
        "body": "15時からでいいですか？",
        "url": "/workspace/chat/gm/0b5e1c3a-2f0d-4a57-9d3e-6f1c2b9a8d10",
        "category": "mention_chat",
        "who": "7d1f0c52-8a3b-4f6e-9c21-3b5a7e9d0f14",
        "app": "claude",
        "direct": 1,
    }

    # The same for one that can be answered in the notification (MIP-4040).
    REPLY_SAMPLE = (
        "AAECAwQFBgcICQoLPCCicrGJpzm3Y9bk2MtUT/Cj5UCZDzMZGl3HpzFLYt1laYzGjfAnfu0mnGwDZKqxDdjHbttS"
        "QFu7dKu++2JsDXG3KcZM8wpDaSbGTNWtIZ9X+KIRBgIwDdKe9q0M393g5Mg708Fwqyn/MQzUeBEMS9tSVYbaoRb/"
        "YMkx/OHUDDfaamT3hPXncWuAPMRatT67FM7BVl1w5zmuc8oFn6KFl7Gt5TeAm+5EhQDsnOzhs96q4/pAuc9eiAbp"
        "pepJpI7DPn3oyWnosP5Wb7DW32P1ppEfiwUfOpiUCNvxjisn5rcQae2V11ZbXAh3gmnXciMV7dWURK8Dq4k1CA8S"
        "/754oySzx/WsuXtfWu0UN9MADmvvg+f05LjkgkdJXDI4loMqOWfveJjp7GP6Tl87brea8a6vYz959/1ytQV7IKYQ"
        "cYvxplIT7wFNxMDXHhk74n9R9y+2s75p+DQmdt/1PXslt0KZoX2y0tY="
    )
    REPLY_CONTENT = {
        "title": "Aoi",
        "subtitle": "",
        "body": "15時からでいいですか？",
        "url": "/workspace/chat/dm/0b5e1c3a-2f0d-4a57-9d3e-6f1c2b9a8d10",
        "category": "chats",
        "reply": {
            "id": "c1f3a5e7-0b2d-4c6e-8a90-1b3d5f7a9c0e",
            "pass": "eyJkIjoiMSJ9:1vXyZ0:abc_DEF-123",
            "chat": "0b5e1c3a-2f0d-4a57-9d3e-6f1c2b9a8d10",
            "thread": "6e8a0c2e-4f61-4b83-9da5-c7e9f1b3d5a7",
        },
    }

    # The same for one whose answer is a comment on a task (MIP-4049).
    COMMENT_SAMPLE = (
        "AAECAwQFBgcICQoLPCCicrGJpzm3Y9bk2MtUT/Cj5UCZDzMZGl3HpzFLYt1laYzGjfAnfu0mnGwDZKqxDdjHbttS"
        "QFu7dKu++2JsDXG3KcZM8wpDaSbGTNWtIZ9X+KIRBgIwDdKe9q0M38ng5Mg708Fwqyn/MQzUeBEMS9tSVYbaoRb/"
        "YMkx/OHUDDfaamT3hPXncWuAPMRatT67FM7BQVRi+BXvMIUan7ydnbG7vHaGkqEbyRePn6/s/5mntehL74lJngbu"
        "pvQQ8NLEPnzoyGnw4qoBM/7e23jpqdAcyxIIZo2QSPKqomNkrYoiUKeN3AJmXBgs8WLaeDEC4qqDROto8P8nUQYR"
        "6MMGxFL8w6Ku+GQcA74BbJUXGD7olrewq5G4gb8HVj8sfqTOqrR4mQ=="
    )
    COMMENT_CONTENT = {
        "title": "Aoi",
        "subtitle": "",
        "body": "15時からでいいですか？",
        "url": "/workspace/chat/pm/0b5e1c3a-2f0d-4a57-9d3e-6f1c2b9a8d10",
        "category": "task_comments",
        "commentReply": {
            "id": "c1f3a5e7-0b2d-4c6e-8a90-1b3d5f7a9c0e",
            "pass": "eyJkIjoiMSJ9:1vXyZ0:abc_DEF-123",
            "task": "42",
        },
    }

    def compose(self, **over):
        words = {
            "key_b64": PHONE_KEY,
            "language": "en",
            "title": "Aoi in Design",
            "subtitle": "Design",
            "body": "Can we start at 3?",
            "url": "/workspace/chat/gm/abc",
            "category": "chats",
            "tag": "chats:abc",
            "badge": 4,
            **over,
        }
        return app_push_message.compose(**words)

    def test_the_format_is_the_one_the_phone_opens(self):
        sealed = app_push_message.seal(PHONE_KEY, self.CONTENT, nonce=bytes(range(12)))
        self.assertEqual(sealed, self.SAMPLE)
        sealed = app_push_message.seal(PHONE_KEY, self.PICTURE_CONTENT, nonce=bytes(range(12)))
        self.assertEqual(sealed, self.PICTURE_SAMPLE)
        sealed = app_push_message.seal(PHONE_KEY, self.REPLY_CONTENT, nonce=bytes(range(12)))
        self.assertEqual(sealed, self.REPLY_SAMPLE)
        sealed = app_push_message.seal(PHONE_KEY, self.COMMENT_CONTENT, nonce=bytes(range(12)))
        self.assertEqual(sealed, self.COMMENT_SAMPLE)

    def test_a_reply_about_a_task_is_under_its_own_name(self):
        given = self.COMMENT_CONTENT["commentReply"]
        words = opened(self.compose(reply=given)[0])
        self.assertEqual(words["commentReply"], given)
        self.assertNotIn("reply", words)

    def test_who_it_is_about_is_inside_the_seal(self):
        who = self.PICTURE_CONTENT["who"]
        payload, collapse_id = self.compose(who=who, app="chatgpt", direct=True)
        words = opened(payload)
        self.assertEqual((words["who"], words["app"], words["direct"]), (who, "chatgpt", 1))
        for word in (who, "chatgpt", "direct", "who"):
            self.assertNotIn(word, in_the_clear(payload) + collapse_id)

    def test_with_nothing_to_pick_a_picture_by_the_seal_holds_the_words_only(self):
        words = opened(self.compose(who="", app=None, direct=False)[0])
        self.assertEqual(sorted(words), ["body", "category", "subtitle", "title", "url"])

    def test_apple_can_read_none_of_the_words(self):
        payload, collapse_id = self.compose()
        text = in_the_clear(payload) + collapse_id
        for word in ("Aoi", "Design", "Can we start", "abc", "workspace", "chats"):
            self.assertNotIn(word, text)
        self.assertEqual(
            opened(payload),
            {
                "title": "Aoi in Design",
                "subtitle": "Design",
                "body": "Can we start at 3?",
                "url": "/workspace/chat/gm/abc",
                "category": "chats",
            },
        )

    def test_a_phone_that_cannot_open_it_shows_a_fixed_sentence(self):
        for language, sentence in app_push_message.FALLBACK_BODY.items():
            payload = json.loads(self.compose(language=language)[0])
            self.assertEqual(payload["aps"]["alert"], {"title": "Genos", "body": sentence})
            self.assertEqual(payload["aps"]["mutable-content"], 1)
        other = json.loads(self.compose(language="de")[0])
        self.assertEqual(other["aps"]["alert"]["body"], "You have a new notification")

    def test_the_same_tag_replaces_and_the_same_address_groups(self):
        first = self.compose()
        second = self.compose(body="Or at 4?")
        self.assertEqual(first[1], second[1])
        self.assertLessEqual(len(first[1].encode()), 64)
        self.assertEqual(
            json.loads(first[0])["aps"]["thread-id"], json.loads(second[0])["aps"]["thread-id"]
        )
        self.assertEqual(json.loads(first[0])["aps"]["badge"], 4)
        self.assertNotIn("badge", json.loads(self.compose(badge=None)[0])["aps"])

    def test_the_comments_of_one_task_group_together(self):
        """Each opens the task at its own comment (MIP-4127)."""

        def group(url):
            return json.loads(self.compose(url=url)[0])["aps"]["thread-id"]

        task = "/workspace/tasks/project/1/task/7"
        self.assertEqual(group(f"{task}/comment/3"), group(f"{task}/comment/41"))
        self.assertEqual(group(f"{task}/comment/3"), group(task))
        self.assertNotEqual(group(f"{task}/comment/3"), group(f"{task}1/comment/3"))
        inbox = group("/workspace/inbox")
        self.assertEqual(group("/workspace/inbox/requests/1"), inbox)
        self.assertEqual(group("/workspace/inbox/activities/2"), inbox)

    def test_the_longest_one_fits_what_apple_takes(self):
        # Four bytes a character, and the characters JSON writes longest.
        for text in ("🙂", "\x01", '"'):
            with self.subTest(text=text):
                payload, _ = self.compose(
                    title=text * 400,
                    subtitle=text * 400,
                    body=text * 400,
                    url="/workspace/tasks/" + "x" * 283,
                    category="ai_app_" + "x" * 40,
                    badge=999999,
                    language="ja",
                    who=str(uuid.uuid4()),
                    app="chatgpt",
                    direct=True,
                    team_id=uuid.uuid4(),
                )
                self.assertLess(len(payload), 4096)
                self.assertEqual(len(opened(payload)["url"]), 300)

    def test_a_control_character_is_sent_as_a_space_and_a_new_line_stays(self):
        words = opened(self.compose(body="a\x00b\tc\nd")[0])
        self.assertEqual(words["body"], "a b c\nd")

    def test_a_team_that_is_not_known_is_left_out(self):
        self.assertNotIn("team", opened(self.compose()[0]))
        team = uuid.UUID(int=3)
        payload, _ = self.compose(team_id=team)
        self.assertEqual(opened(payload)["team"], str(team))
        self.assertNotIn(str(team), in_the_clear(payload))

    def test_an_address_too_long_to_carry_is_left_out(self):
        self.assertEqual(opened(self.compose(url="/" + "x" * 400)[0])["url"], "")


@override_settings(**CONFIGURED)
class ApnsSenderTests(BaseAPITestCase):
    def setUp(self):
        super().setUp()
        apns_sender.reset()
        self.addCleanup(apns_sender.reset)
        # For the worker thread's own connection; here it would close the test's.
        closer = mock.patch.object(apns_sender, "close_old_connections")
        closer.start()
        self.addCleanup(closer.stop)
        self.requests = []
        self.answers = []
        transport = httpx.MockTransport(self._answer)
        patcher = mock.patch.object(
            apns_sender, "_new_client", side_effect=lambda: httpx.Client(transport=transport)
        )
        patcher.start()
        self.addCleanup(patcher.stop)
        session = AppSession.objects.create(
            user=self.user,
            client_id="iphone",
            token_version=self.user.token_version,
            password_stamp="",
            ts_authenticated_at=timezone.now(),
            held_hash="x",
            ts_created_at=timezone.now(),
            ts_renewed_at=timezone.now(),
            expires_at=timezone.now() + timedelta(days=30),
        )
        self.device = AppPushDevice.objects.create(
            user=self.user,
            session=session,
            token=TOKEN,
            environment="production",
            topic="dev.genosai.app",
            key=PHONE_KEY,
        )

    def _answer(self, request):
        self.requests.append(request)
        answer = self.answers.pop(0) if self.answers else (200, None)
        if isinstance(answer, Exception):
            raise answer
        status, reason = answer
        return httpx.Response(status, json={"reason": reason} if reason else None)

    def send(self, *answers, **over):
        self.answers = list(answers)
        apns_sender.send_app_push(
            **{
                "device_pk": self.device.pk,
                "token": TOKEN,
                "environment": "production",
                "topic": "dev.genosai.app",
                "payload": b'{"aps":{}}',
                "collapse_id": "abc",
                **over,
            }
        )

    def row(self):
        return AppPushDevice.objects.filter(pk=self.device.pk).first()

    def test_the_request_is_the_one_apple_asks_for(self):
        self.send()
        (request,) = self.requests
        self.assertEqual(str(request.url), f"https://api.push.apple.com/3/device/{TOKEN}")
        self.assertEqual(request.headers["apns-topic"], "dev.genosai.app")
        self.assertEqual(request.headers["apns-push-type"], "alert")
        self.assertEqual(request.headers["apns-priority"], "10")
        self.assertEqual(request.headers["apns-collapse-id"], "abc")
        self.assertGreater(int(request.headers["apns-expiration"]), timezone.now().timestamp())
        token = request.headers["authorization"].removeprefix("bearer ")
        self.assertEqual(jwt.get_unverified_header(token)["kid"], "KEY1234567")
        claims = jwt.decode(token, SIGNING_KEY.public_key(), algorithms=["ES256"])
        self.assertEqual(claims["iss"], "TEAM123456")
        self.assertLess(abs(claims["iat"] - timezone.now().timestamp()), 60)

    def test_a_ring_is_not_kept_for_later(self):
        self.send(ttl=30)
        left = int(self.requests[0].headers["apns-expiration"]) - timezone.now().timestamp()
        self.assertLessEqual(left, 30)

    def test_what_is_not_urgent_may_wait_for_the_battery(self):
        self.send(urgent=False)
        self.assertEqual(self.requests[0].headers["apns-priority"], "5")

    def test_a_development_build_goes_to_apples_other_host(self):
        self.send(environment="sandbox")
        self.assertEqual(self.requests[0].url.host, "api.sandbox.push.apple.com")

    def test_an_unknown_environment_is_not_sent(self):
        self.send(environment="elsewhere")
        self.assertEqual(self.requests, [])

    def test_the_provider_token_is_used_again_and_then_renewed(self):
        self.send()
        self.send()
        first, second = (r.headers["authorization"] for r in self.requests)
        self.assertEqual(first, second)
        later = apns_sender.time.time() + 45 * 60
        with mock.patch.object(apns_sender.time, "time", return_value=later):
            self.send()
        self.assertNotEqual(self.requests[2].headers["authorization"], first)

    def test_an_expired_provider_token_is_made_again_once(self):
        self.send((403, "ExpiredProviderToken"), (200, None))
        self.assertEqual(len(self.requests), 2)

    def test_a_connection_apple_closed_is_replaced_once(self):
        self.send(httpx.RemoteProtocolError("closed"), (200, None))
        self.assertEqual(len(self.requests), 2)

    def test_an_app_that_is_gone_is_forgotten(self):
        self.send((410, "Unregistered"))
        self.assertIsNone(self.row())

    def test_a_token_apple_does_not_know_is_put_aside(self):
        for reason in ("BadDeviceToken", "DeviceTokenNotForTopic"):
            self.send((400, reason))
            self.assertFalse(self.row().is_active)

    def test_other_refusals_change_nothing(self):
        for answer in ((429, "TooManyRequests"), (500, None), (403, "InvalidProviderToken")):
            self.send(answer)
        self.assertTrue(self.row().is_active)

    def test_a_refusal_for_an_old_token_leaves_the_new_one(self):
        AppPushDevice.objects.filter(pk=self.device.pk).update(token="cd" * 32)
        self.send((410, "Unregistered"))
        self.assertIsNotNone(self.row())

    def test_nothing_it_logs_holds_the_token_or_the_message(self):
        with self.assertLogs(apns_sender.logger, "INFO") as logs:
            self.send((400, "BadDeviceToken"), payload=b'{"secret":"words"}')
            self.send((500, "Internal Server Error <html>"))
            self.send(httpx.ConnectError(f"cannot reach /3/device/{TOKEN}"))
        joined = "\n".join(logs.output)
        self.assertNotIn(TOKEN, joined)
        self.assertNotIn("words", joined)
        self.assertNotIn("<html>", joined)

    def test_without_the_key_nothing_is_sent(self):
        with override_settings(APNS_PRIVATE_KEY=""):
            self.send()
        self.assertEqual(self.requests, [])


class _FakeApns:
    """An HTTP/2 server with TLS that answers as Apple does and keeps what it was sent."""

    def __init__(self):
        key = ec.generate_private_key(ec.SECP256R1())
        name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "localhost")])
        now = datetime.now(UTC)
        certificate = (
            x509.CertificateBuilder()
            .subject_name(name)
            .issuer_name(name)
            .public_key(key.public_key())
            .serial_number(x509.random_serial_number())
            .not_valid_before(now - timedelta(minutes=1))
            .not_valid_after(now + timedelta(hours=1))
            .add_extension(x509.SubjectAlternativeName([x509.DNSName("localhost")]), False)
            .add_extension(x509.BasicConstraints(ca=True, path_length=None), True)
            .sign(key, hashes.SHA256())
        )
        self.directory = tempfile.TemporaryDirectory()
        self.cafile = f"{self.directory.name}/cert.pem"
        with open(self.cafile, "wb") as handle:
            handle.write(certificate.public_bytes(serialization.Encoding.PEM))
        keyfile = f"{self.directory.name}/key.pem"
        with open(keyfile, "w") as handle:
            handle.write(_pem(key))
        self.context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        self.context.load_cert_chain(self.cafile, keyfile)
        self.context.set_alpn_protocols(["h2"])
        self.listener = socket.create_server(("127.0.0.1", 0))
        self.url = f"https://localhost:{self.listener.getsockname()[1]}"
        self.received = []  # (connection number, headers, body)
        self.connections = 0
        self.sockets = []
        threading.Thread(target=self._accept, daemon=True).start()

    def _accept(self):
        while True:
            try:
                raw, _ = self.listener.accept()
            except OSError:
                return
            self.connections += 1
            threading.Thread(target=self._serve, args=(raw, self.connections), daemon=True).start()

    def _serve(self, raw, number):
        try:
            sock = self.context.wrap_socket(raw, server_side=True)
            self.sockets.append(sock)
            conn = h2.connection.H2Connection(h2.config.H2Configuration(client_side=False))
            conn.initiate_connection()
            sock.sendall(conn.data_to_send())
            streams = {}
            while data := sock.recv(65535):
                for event in conn.receive_data(data):
                    if isinstance(event, h2.events.RequestReceived):
                        headers = {k.decode(): v.decode() for k, v in event.headers}
                        streams[event.stream_id] = [headers, b""]
                    elif isinstance(event, h2.events.DataReceived):
                        streams[event.stream_id][1] += event.data
                        conn.acknowledge_received_data(
                            event.flow_controlled_length, event.stream_id
                        )
                    elif isinstance(event, h2.events.StreamEnded):
                        headers, body = streams.pop(event.stream_id)
                        self.received.append((number, headers, body))
                        conn.send_headers(event.stream_id, [(":status", "200")], end_stream=True)
                sock.sendall(conn.data_to_send())
        except OSError:
            pass  # the test is over, or closed the connection on purpose

    def hang_up(self):
        for sock in self.sockets:
            try:
                sock.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass

    def close(self):
        self.listener.close()
        self.hang_up()
        self.directory.cleanup()


@override_settings(**CONFIGURED)
class ApnsOverHttp2Tests(SimpleTestCase):
    databases = {"default"}

    def setUp(self):
        self.apple = _FakeApns()
        self.addCleanup(self.apple.close)
        apns_sender.reset()
        self.addCleanup(apns_sender.reset)
        closer = mock.patch.object(apns_sender, "close_old_connections")
        closer.start()
        self.addCleanup(closer.stop)
        make = apns_sender.httpx.Client
        patcher = mock.patch.object(
            apns_sender.httpx,
            "Client",
            side_effect=lambda **kw: make(
                verify=ssl.create_default_context(cafile=self.apple.cafile), **kw
            ),
        )
        patcher.start()
        self.addCleanup(patcher.stop)

    def send(self, body: bytes):
        with override_settings(APNS_HOSTS={"production": self.apple.url}):
            apns_sender.send_app_push(
                device_pk=uuid.uuid4(),
                token=TOKEN,
                environment="production",
                topic="dev.genosai.app",
                payload=body,
                collapse_id="abc",
            )

    def test_it_speaks_http2_and_keeps_one_connection(self):
        self.send(b'{"aps":{"badge":1}}')
        self.send(b'{"aps":{"badge":2}}')
        self.assertEqual(
            [(number, body) for number, _, body in self.apple.received],
            [(1, b'{"aps":{"badge":1}}'), (1, b'{"aps":{"badge":2}}')],
        )
        headers = self.apple.received[0][1]
        self.assertEqual(headers[":method"], "POST")
        self.assertEqual(headers[":path"], f"/3/device/{TOKEN}")
        self.assertEqual(headers["apns-topic"], "dev.genosai.app")
        token = headers["authorization"].removeprefix("bearer ")
        jwt.decode(token, SIGNING_KEY.public_key(), algorithms=["ES256"])

    def test_the_device_token_reaches_no_log(self):
        with self.assertNoLogs("httpx", "INFO"):
            self.send(b"{}")
        self.assertEqual(len(self.apple.received), 1)

    def test_a_connection_that_went_away_is_made_again(self):
        self.send(b"{}")
        self.apple.hang_up()
        self.send(b"{}")
        self.assertEqual([number for number, _, _ in self.apple.received], [1, 2])


@override_settings(APP_SESSION_ENABLED=True, CACHES=LOCMEM, **CONFIGURED)
class _AppBase(BaseAPITestCase):
    def setUp(self):
        super().setUp()
        cache.clear()
        self.addCleanup(cache.clear)
        for user in (self.user, self.user2):
            user.is_email_verified = True
            user.save(update_fields=["is_email_verified"])

    def sign_in(self, email="test@example.com", password=PASSWORD) -> tuple[APIClient, dict]:
        response = APIClient().post(SIGN_IN, {"email": email, "password": password}, format="json")
        self.assertEqual(response.status_code, 200, response.content)
        tokens = response.json()
        client = APIClient()
        client.credentials(HTTP_AUTHORIZATION=f"Bearer {tokens['access']}")
        return client, tokens

    def register(self, client=None, **over):
        client = client or self.sign_in()[0]
        response = client.post(PUSH, registration(**over), format="json")
        self.assertEqual(response.status_code, 204, response.content)
        return client


class RegistrationTests(_AppBase):
    def test_a_phone_registers_and_takes_itself_off(self):
        client = self.register()
        device = AppPushDevice.objects.get()
        self.assertEqual(device.user, self.user)
        self.assertEqual(device.topic, "dev.genosai.app")
        self.assertEqual(device.key, PHONE_KEY)
        self.assertEqual(client.delete(PUSH).status_code, 204)
        self.assertFalse(AppPushDevice.objects.exists())

    def test_an_app_says_whether_it_has_calls(self):
        client = self.register()
        self.assertIs(AppPushDevice.objects.get().calls, False)
        self.register(client, calls=True)
        self.assertIs(AppPushDevice.objects.get().calls, True)
        # An older app put back on the phone says nothing about it.
        self.register(client)
        self.assertIs(AppPushDevice.objects.get().calls, False)

    def test_registering_again_keeps_one_row_and_turns_it_back_on(self):
        client = self.register()
        AppPushDevice.objects.update(is_active=False)
        self.register(client, token="cd" * 32)
        device = AppPushDevice.objects.get()
        self.assertEqual(device.token, "cd" * 32)
        self.assertTrue(device.is_active)

    def test_a_phone_belongs_to_whoever_signed_in_on_it_last(self):
        self.register()
        self.register(self.sign_in("other@example.com", "otherpass123")[0])
        self.assertEqual(AppPushDevice.objects.get().user, self.user2)

    def test_a_web_session_has_no_phone_to_register(self):
        self.authenticate(self.user)
        self.assertEqual(self.client.post(PUSH, registration(), format="json").status_code, 403)
        self.assertEqual(self.client.delete(PUSH).status_code, 403)

    def test_it_asks_for_a_sign_in(self):
        self.assertEqual(APIClient().post(PUSH, registration(), format="json").status_code, 401)

    def test_while_there_is_no_apns_key_nobody_is_registered(self):
        client = self.sign_in()[0]
        self.assertEqual(client.get(PUSH).json(), {"enabled": True})
        with override_settings(**NOT_CONFIGURED):
            self.assertEqual(client.get(PUSH).json(), {"enabled": False})
            self.assertEqual(client.post(PUSH, registration(), format="json").status_code, 404)
        self.assertFalse(AppPushDevice.objects.exists())

    def test_what_is_not_a_phones_registration_is_refused(self):
        client = self.sign_in()[0]
        for over in (
            {"token": "../../3/device"},
            {"token": "xyz"},
            {"environment": "staging"},
            {"bundle_id": "com.example.other"},
            {"key": base64.b64encode(b"short").decode()},
            {"key": "not base64 !"},
        ):
            response = client.post(PUSH, registration(**over), format="json")
            self.assertEqual(response.status_code, 400, over)

    def test_signing_out_ends_it(self):
        client, tokens = self.sign_in()
        self.register(client)
        APIClient().post(END, {"renewal_token": tokens["renewal_token"]}, format="json")
        self.assertFalse(AppPushDevice.objects.exists())

    def test_signing_out_everywhere_ends_it(self):
        self.register()
        end_all_credentials(self.user, by="password_reset")
        self.assertFalse(AppPushDevice.objects.exists())

    def test_signing_out_the_others_keeps_this_phone(self):
        self.register()
        mine = AppPushDevice.objects.get().session_id.hex
        end_other_sessions(self.user, keep_family=mine)
        self.assertEqual(AppPushDevice.objects.count(), 1)
        end_other_sessions(self.user, keep_family="")
        self.assertFalse(AppPushDevice.objects.exists())

    def test_deleting_the_account_ends_it(self):
        self.register(self.sign_in("other@example.com", "otherpass123")[0])
        delete_account(self.user2)
        self.assertFalse(AppPushDevice.objects.exists())

    def test_a_session_that_ran_out_is_not_reachable(self):
        self.register()
        self.assertEqual(len(app_push_devices.reachable(self.user.id)), 1)
        AppSession.objects.update(expires_at=timezone.now() - timedelta(seconds=1))
        self.assertEqual(app_push_devices.reachable(self.user.id), [])

    def test_a_session_from_before_a_sign_out_everywhere_is_not_reachable(self):
        self.register()
        self.user.token_version += 1
        self.user.save(update_fields=["token_version"])
        self.assertEqual(app_push_devices.reachable(self.user.id), [])


class PhonePushBase(_AppBase):
    """One registered phone; what is sent lands in `self.phones` and `self.web`."""

    def setUp(self):
        super().setUp()
        self.register()
        self.web = []
        self.phones = []
        for name, value in (
            ("vapid_configured", mock.Mock(return_value=True)),
            ("send_web_push", mock.Mock(side_effect=lambda **kw: self.web.append(kw))),
            ("send_app_push", mock.Mock(side_effect=lambda **kw: self.phones.append(kw))),
        ):
            patcher = mock.patch.object(webpush_dispatch, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        for pool in (webpush_dispatch._executor, webpush_dispatch._app_executor):
            patcher = mock.patch.object(pool, "submit", side_effect=lambda fn, **kw: fn(**kw))
            patcher.start()
            self.addCleanup(patcher.stop)

    def message(self, kind=ChannelKind.GM, root=None):
        return SimpleNamespace(
            channel=SimpleNamespace(kind=kind, id=uuid.UUID(int=7), title="Design"),
            sender=SimpleNamespace(username="Aoi", profile_image_file_name=""),
            body_text="Can we start at 3?",
            thread_root_id=root,
            channel_id=uuid.UUID(int=7),
            task_id=None,
            metadata={},
        )

    def push(self, message=None):
        webpush_dispatch.dispatch_push_for_message(message or self.message(), [self.user.id])

    def browser(self, endpoint, user_agent="", device_id=""):
        PushSubscription.objects.create(
            user=self.user,
            endpoint=endpoint,
            p256dh="p",
            auth="a",
            user_agent=user_agent,
            device_id=device_id,
        )

    def iphone_web_app(self, device_id="pwa-1"):
        self.browser(
            "https://web.push.apple.com/abc",
            "Mozilla/5.0 (iPhone; CPU iPhone OS 18_0 like Mac OS X)",
            device_id,
        )


class PhonePushTests(PhonePushBase):
    """The same gate as the browser's, and one notification for each phone."""

    def test_the_phone_gets_who_where_and_how_it_starts(self):
        self.push()
        (sent,) = self.phones
        self.assertEqual(sent["token"], TOKEN)
        self.assertEqual(sent["topic"], "dev.genosai.app")
        words = opened(sent["payload"])
        self.assertEqual(words["title"], "Aoi in Design")
        self.assertEqual(words["subtitle"], "")  # the title names it
        self.assertEqual(words["body"], "Can we start at 3?")
        self.assertEqual(words["url"], f"/workspace/chat/gm/{uuid.UUID(int=7)}")

    def test_where_is_said_when_the_title_does_not(self):
        webpush_dispatch._queue_push(
            recipient_id=self.user.id,
            category="task_comments",
            title="Aoi commented",
            body="",
            url="/",
            tag="x",
            place="Design",
        )
        self.assertEqual(opened(self.phones[0]["payload"])["subtitle"], "Design")

    def test_a_message_says_who_wrote_it_and_that_it_is_written_to_people(self):
        message = self.message()
        message.sender.pk = self.user2.id
        self.push(message)
        words = opened(self.phones[0]["payload"])
        self.assertEqual((words["who"], words["direct"]), (str(self.user2.id), 1))
        self.assertNotIn("app", words)

    def test_what_an_ai_app_did_says_which_app_by_the_web_push_rule(self):
        for family, said in (("claude", "claude"), ("chatgpt", "chatgpt"), ("Claude", None)):
            with self.subTest(family=family):
                self.phones.clear()
                webpush_dispatch._queue_push(
                    recipient_id=self.user.id,
                    category="comments",
                    title="t",
                    body="",
                    url="/",
                    tag="x",
                    app_family=family,
                )
                words = opened(self.phones[0]["payload"])
                self.assertEqual(words.get("app"), said)
                self.assertNotIn("direct", words)

    def test_only_what_is_written_to_people_is_direct(self):
        def row(atype, meta=None, surface=None, message=None):
            return SimpleNamespace(
                activity_type=atype,
                actor=SimpleNamespace(username="Aoi"),
                actor_id=self.user2.id,
                channel=SimpleNamespace(kind=ChannelKind.GM, id=uuid.UUID(int=7)),
                message_id=None,
                message=message,
                surface_type=surface,
                meta=meta or {},
            )

        comment = SimpleNamespace(metadata={"taskCommentId": 5}, is_thread_reply=False)
        written = {
            "chat mention": row(ActivityType.MENTION),
            "task mention": row(ActivityType.MENTION, {"taskId": 1}, SURFACE_TASK_BODY),
            "note mention": row(ActivityType.MENTION, {"noteId": 1}, SURFACE_PERSONAL_NOTE),
            "comment mention": row(ActivityType.MENTION, {"isComment": True}, SURFACE_TASK_NOTE),
            "thread reply": row(ActivityType.THREAD_REPLY),
            "task comment": row(ActivityType.THREAD_REPLY, message=comment),
            "note comment": row(
                ActivityType.THREAD_REPLY, {"isCommentParticipant": True}, SURFACE_PERSONAL_NOTE
            ),
        }
        notices = {
            "assignment": row(ActivityType.MENTION, {"taskAssign": True}),
            "rule move": row(ActivityType.MENTION, {"taskAssign": True, "ruleMove": True}),
            "reaction": row(ActivityType.REACTION, {"emoji": "thumbs_up"}),
            "closed task": row(ActivityType.THREAD_REPLY, {"taskClosed": True}),
            "ai app": row(ActivityType.AI_APP, {"app": "Claude", "verb": "created"}),
        }
        notices["closed task"].channel = None
        written["note comment"].channel = None
        for name, act in (written | notices).items():
            with self.subTest(name=name):
                spec = webpush_dispatch._push_spec(act)
                self.assertEqual(spec.get("direct", False), name in written)

    def test_an_activity_carries_it_to_the_phone_and_an_inbox_item_does_not(self):
        act = SimpleNamespace(
            id=uuid.uuid4(),
            activity_type=ActivityType.MENTION,
            recipient_id=self.user.id,
            actor=self.user2,
            actor_id=self.user2.id,
            channel=None,
            message_id=None,
            message=None,
            surface_type=SURFACE_PERSONAL_NOTE,
            meta={"noteId": 1, "via": {"kind": "oauth", "app": "claude"}},
        )
        # The note is one the reader may open: a card for one they may not carries no mark.
        with mock.patch.object(
            webpush_dispatch, "minimal_card_ids_failing_closed", return_value=set()
        ):
            webpush_dispatch.dispatch_push_for_activities([act])
        words = opened(self.phones[0]["payload"])
        self.assertEqual(
            (words["who"], words["app"], words["direct"]), (str(self.user2.id), "claude", 1)
        )
        item = SimpleNamespace(
            item_id=1,
            item_type=1,
            item_body={},
            sender=self.user2,
            receiver_id=self.user.id,
            team_id=None,
        )
        webpush_dispatch.dispatch_push_for_inbox_item(item)
        words = opened(self.phones[1]["payload"])
        self.assertEqual(words["who"], str(self.user2.id))
        self.assertNotIn("direct", words)

    def test_a_direct_chat_has_no_where(self):
        self.push(self.message(kind=ChannelKind.DM))
        self.assertEqual(opened(self.phones[0]["payload"])["subtitle"], "")

    def of_team(self, team, **over):
        message = self.message(**over)
        message.channel.team_id = team.team_id
        self.push(message)
        return opened(self.phones[-1]["payload"])

    def test_the_phone_is_told_the_team_and_reads_its_name_when_another_is_open(self):
        # MIP-3903: a tap changes the app to that team.
        other = TeamMaster.objects.create(
            team_name="Kiosk Works", team_email="kiosk@example.com", owner=self.user2
        )
        TeamMembers.objects.create(team=other, attendee=self.user)
        AppPushDevice.objects.update(team_id=self.team.team_id)

        here = self.of_team(self.team)
        self.assertEqual((here["team"], here["subtitle"]), (str(self.team.team_id), ""))
        there = self.of_team(other)
        self.assertEqual((there["team"], there["subtitle"]), (str(other.team_id), "Kiosk Works"))
        # A direct chat is between two people: no team is named.
        direct = self.of_team(other, kind=ChannelKind.DM)
        self.assertEqual((direct["team"], direct["subtitle"]), (str(other.team_id), ""))
        webpush_dispatch._queue_push(
            recipient_id=self.user.id,
            category="task_comments",
            title="Aoi commented",
            body="",
            url="/",
            tag="x",
            place="Design",
            team_id=other.team_id,
        )
        words = opened(self.phones[-1]["payload"])
        self.assertEqual(words["subtitle"], "Design (Kiosk Works)")

    def test_an_app_that_never_said_its_team_reads_no_name(self):
        words = self.of_team(self.team)
        self.assertEqual((words["team"], words["subtitle"]), (str(self.team.team_id), ""))

    def test_a_team_the_person_has_left_is_not_told(self):
        left = TeamMaster.objects.create(
            team_name="Left", team_email="left@example.com", owner=self.user2
        )
        TeamMembers.objects.create(team=left, attendee=self.user, is_deleted=True)
        AppPushDevice.objects.update(team_id=self.team.team_id)
        # A direct chat started there goes on in the one team they are still on.
        words = self.of_team(left, kind=ChannelKind.DM)
        self.assertEqual((words["team"], words["subtitle"]), (str(self.team.team_id), ""))

    def test_a_reply_opens_its_thread_on_the_phone_and_in_the_browser(self):
        root = uuid.UUID(int=9)
        self.browser("https://fcm.googleapis.com/x")
        self.push(self.message(root=root))
        thread = f"/workspace/chat/gm/{uuid.UUID(int=7)}/thread/{root}"
        self.assertEqual(opened(self.phones[0]["payload"])["url"], thread)
        self.assertEqual(self.web[0]["payload"]["url"], thread)

    def test_the_icon_says_what_the_server_counts(self):
        # The app's number for the phone, the web app's for the browser (MIP-3487).
        self.browser("https://push.example/1")
        with (
            mock.patch.object(webpush_dispatch, "app_badge_total", return_value=6),
            mock.patch.object(webpush_dispatch, "unread_badge_total", return_value=4),
        ):
            self.push()
        self.assertEqual(json.loads(self.phones[0]["payload"])["aps"]["badge"], 6)
        self.assertEqual(self.web[0]["payload"]["badge_count"], 4)

    def test_a_number_that_cannot_be_counted_leaves_the_icon_as_it_is(self):
        with mock.patch.object(webpush_dispatch, "app_badge_total", return_value=None):
            self.push()
        self.assertNotIn("badge", json.loads(self.phones[0]["payload"])["aps"])

    def test_a_muted_chat_reaches_no_phone(self):
        NotificationPreference.objects.create(
            user=self.user, muted_chats=[{"chat_type": 2, "chat_id": str(uuid.UUID(int=7))}]
        )
        self.push()
        self.assertEqual(self.phones, [])

    def test_snooze_reaches_no_phone(self):
        NotificationPreference.objects.create(
            user=self.user, snooze_until=timezone.now() + timedelta(hours=1)
        )
        self.push()
        self.assertEqual(self.phones, [])

    def test_one_event_is_one_notification_on_an_iphone_with_the_web_app_too(self):
        self.iphone_web_app()
        self.browser("https://fcm.googleapis.com/laptop", "Mozilla/5.0 (Macintosh)")
        self.browser("https://web.push.apple.com/mac", "Mozilla/5.0 (Macintosh)")
        self.push()
        self.assertEqual(len(self.phones), 1)
        self.assertEqual(
            sorted(sent["endpoint"] for sent in self.web),
            ["https://fcm.googleapis.com/laptop", "https://web.push.apple.com/mac"],
        )

    def test_an_iphone_without_the_app_keeps_its_web_notification(self):
        AppPushDevice.objects.all().delete()
        self.iphone_web_app()
        self.push()
        self.assertEqual(len(self.web), 1)

    def test_looking_at_the_web_app_on_the_iphone_keeps_the_phone_quiet(self):
        self.iphone_web_app()
        presence.mark_beat(self.user.id, None, "pwa-1")
        webpush_dispatch._queue_push(
            recipient_id=self.user.id, category="chats", title="t", body="", url="/", tag="x"
        )
        self.assertEqual((self.web, self.phones), ([], []))

    def test_what_waits_for_nobody_looking_also_counts_the_app(self):
        presence.mark_beat(self.user.id, None, "iphone-1")
        sent = webpush_dispatch._queue_push(
            recipient_id=self.user.id,
            category="ai_app_task_created",
            title="t",
            body="",
            url="/",
            tag="x",
            presence_scope="user",
        )
        self.assertFalse(sent)
        self.assertEqual(self.phones, [])

    def test_a_call_reaches_an_app_that_has_them_with_its_time_and_sound(self):
        def call(**over):
            self.phones.clear()
            webpush_dispatch._queue_push(
                recipient_id=self.user.id,
                category="huddle_ring",
                title="Aoi is calling you",
                body="",
                url="/",
                tag="huddle:1",
                is_call=True,
                **over,
            )

        call()
        self.assertEqual(self.phones, [])
        AppPushDevice.objects.update(calls=True)
        call(delivery={"ttl": 30, "urgency": "high"})
        (ring,) = self.phones
        self.assertEqual(ring["ttl"], 30)
        self.assertEqual(json.loads(ring["payload"])["aps"]["sound"], "default")
        self.assertEqual(opened(ring["payload"])["category"], "huddle_ring")
        call(card={"silent": True})
        (quiet,) = self.phones
        self.assertNotIn("sound", json.loads(quiet["payload"])["aps"])
        self.assertNotIn("ttl", quiet)

    def test_the_app_is_sent_to_while_open_and_decides_itself(self):
        presence.mark_beat(self.user.id, None, "iphone-1")
        self.push()
        self.assertEqual(len(self.phones), 1)

    def test_without_the_key_the_browsers_are_as_before(self):
        self.iphone_web_app()
        with override_settings(**NOT_CONFIGURED):
            self.push()
        self.assertEqual(self.phones, [])
        self.assertEqual(len(self.web), 1)

    def test_phones_alone_are_enough_to_push(self):
        webpush_dispatch.vapid_configured.return_value = False
        self.push()
        self.assertEqual(len(self.phones), 1)

    def test_a_bad_row_stops_no_other_push(self):
        self.browser("https://fcm.googleapis.com/laptop")
        AppPushDevice.objects.update(key="not a key")
        self.push()
        self.assertEqual(self.phones, [])
        self.assertEqual(len(self.web), 1)


class NoCredentialsInSettingsTests(SimpleTestCase):
    def test_a_test_run_has_no_apple_key(self):
        self.assertEqual(settings.APNS_PRIVATE_KEY, "")
