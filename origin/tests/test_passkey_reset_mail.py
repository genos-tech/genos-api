"""The reset email says how many passkeys the account has, because a reset keeps them."""

import secrets

from django.core import mail
from django.core.cache import caches
from django.test import override_settings
from django.urls import reverse

from origin.models.common.passkey_models import UserPasskey
from origin.tests.test_base import BaseAPITestCase

LINK = "http://localhost:3000/workspace?settings=security"
LINE = "Passkeys on your account: {}."


@override_settings(
    PASSKEYS_ENABLED=True,
    FRONTEND_BASE_URL="http://localhost:3000",
    EMAIL_BACKEND="django.core.mail.backends.locmem.EmailBackend",
)
class TestResetMailNamesThePasskeys(BaseAPITestCase):
    def setUp(self):
        super().setUp()
        caches["default"].clear()
        self.addCleanup(caches["default"].clear)

    def add_passkey(self, user):
        UserPasskey.objects.create(
            user=user,
            credential_id=secrets.token_bytes(32),
            public_key=b"key",
            label="Test device",
        )

    def request_reset(self):
        mail.outbox = []
        with self.captureOnCommitCallbacks(execute=True):
            res = self.client.post(
                reverse("password_reset_request"), {"email": self.user.email}, format="json"
            )
        self.assertEqual(res.status_code, 200)
        self.assertEqual(len(mail.outbox), 1)
        sent = mail.outbox[0]
        return sent.body, sent.alternatives[0][0]

    def test_the_count_and_the_link_are_in_both_parts(self):
        self.add_passkey(self.user)
        self.add_passkey(self.user)
        self.add_passkey(self.user2)
        for part in self.request_reset():
            self.assertIn(LINE.format(2), part)
            self.assertIn(LINK, part)

    def test_nothing_is_added_without_a_passkey(self):
        self.add_passkey(self.user2)
        for part in self.request_reset():
            self.assertNotIn("Passkeys on your account", part)

    @override_settings(PASSKEYS_ENABLED=False)
    def test_nothing_is_added_while_the_switch_is_off(self):
        self.add_passkey(self.user)
        for part in self.request_reset():
            self.assertNotIn("Passkeys on your account", part)
