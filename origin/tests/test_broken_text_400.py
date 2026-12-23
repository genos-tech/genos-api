"""Sign-in and account routes refuse broken Unicode text with a 400 (MIP-3540).

JSON can spell half of a surrogate pair (`"\\ud800"`), which is not text: it cannot be encoded,
hashed or stored. `TextJSONParser` refuses such a body before a view reads a field of it.
"""

import json

from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.test import override_settings
from rest_framework.test import APIClient

from origin.tests.test_base import BaseAPITestCase

User = get_user_model()

BROKEN = "\ud800"
EMAIL = "text@example.com"
PASSWORD = "testpass123"

WEB = "/api/v2/user/signin/"
APP = "/api/v2/app/session/"


@override_settings(APP_SESSION_ENABLED=True, PASSKEYS_ENABLED=True)
class BrokenTextTests(BaseAPITestCase):
    def setUp(self):
        super().setUp()
        cache.clear()
        self.member = User.objects.create_user(
            username="Text", email=EMAIL, password=PASSWORD, is_email_verified=True
        )

    def post(self, url, body, *, as_user=None, method="post"):
        cache.clear()
        client = APIClient(raise_request_exception=False)
        if as_user is not None:
            client.force_authenticate(as_user)
        return getattr(client, method)(url, json.dumps(body), content_type="application/json")

    def assertRefused(self, url, body, **kwargs):
        with self.subTest(url=url, body=ascii(body)):
            response = self.post(url, body, **kwargs)
            self.assertEqual(response.status_code, 400, response.content)

    def test_the_email(self):
        for url in (WEB, f"{APP}password/"):
            self.assertRefused(url, {"email": BROKEN, "password": PASSWORD})

    def test_the_two_step_token(self):
        body = {"mfa_token": f"{BROKEN}:a:b", "code": "123456", "credential": {}}
        for url in (
            f"{WEB}mfa/",
            f"{WEB}mfa/passkey/options/",
            f"{WEB}mfa/passkey/",
            f"{APP}mfa/",
            f"{APP}mfa/passkey/options/",
            f"{APP}mfa/passkey/",
        ):
            self.assertRefused(url, body)

    def test_the_challenge_id_and_the_credential(self):
        for url in (f"{WEB}passkey/verify/", f"{APP}passkey/verify/"):
            self.assertRefused(url, {"challenge_id": BROKEN, "credential": {}})
            self.assertRefused(url, {"challenge_id": "x", "credential": {"response": [BROKEN]}})
            self.assertRefused(url, {"challenge_id": "x", "credential": {BROKEN: 1}})

    def test_the_password_and_the_code(self):
        for url in (WEB, f"{APP}password/"):
            self.assertRefused(url, {"email": EMAIL, "password": BROKEN})
        for url in (f"{WEB}mfa/", f"{APP}mfa/"):
            self.assertRefused(url, {"mfa_token": "a:b:c", "code": BROKEN})

    def test_sign_up_and_password_reset(self):
        signup = {"username": "n", "password": PASSWORD, "accepted_terms": True}
        self.assertRefused("/api/v2/user/signup/", {**signup, "email": f"{BROKEN}@example.com"})
        self.assertRefused("/api/v2/user/password-reset/request/", {"email": BROKEN})
        self.assertRefused(
            "/api/v2/user/password-reset/confirm/", {"token": BROKEN, "new_password": PASSWORD}
        )
        self.assertRefused("/api/v2/user/verify-email/resend/", {"email": BROKEN})

    def test_the_password_of_someone_signed_in(self):
        for url in (
            "/api/v2/user/confirm-password/",
            "/api/v2/user/mfa/setup/",
            "/api/v2/user/mfa/disable/",
            "/api/v2/user/mfa/recovery-codes/",
        ):
            self.assertRefused(url, {"password": BROKEN}, as_user=self.member)
        self.assertRefused(
            "/api/v2/user/account/",
            {"confirm": "DELETE", "password": BROKEN},
            as_user=self.member,
            method="delete",
        )
        self.assertTrue(User.objects.filter(pk=self.member.pk, is_deleted=False).exists())

    def test_the_answer_is_the_same_with_and_without_an_account(self):
        for url in (WEB, f"{APP}password/", "/api/v2/user/password-reset/request/"):
            with self.subTest(url=url):
                known = self.post(url, {"email": EMAIL, "password": BROKEN})
                unknown = self.post(url, {"email": "nobody@example.com", "password": BROKEN})
                self.assertEqual(known.status_code, unknown.status_code)
                self.assertEqual(known.content, unknown.content)

    def test_text_outside_the_basic_plane_is_still_read(self):
        """An emoji travels as a surrogate PAIR in JSON, which is ordinary text."""
        password = "pw-\U0001f600-123456-long"
        self.member.set_password(password)
        self.member.save(update_fields=["password"])
        for url in (WEB, f"{APP}password/"):
            with self.subTest(url=url):
                response = self.post(url, {"email": EMAIL, "password": password})
                self.assertEqual(response.status_code, 200, response.content)
