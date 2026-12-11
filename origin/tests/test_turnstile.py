"""MIP-2294: the Turnstile human check on sign-up, sign-in and password-reset request.

siteverify is always mocked: no test calls Cloudflare.
"""

from __future__ import annotations

from unittest import mock

import requests
from django.core.cache import cache
from django.test import override_settings

from origin.models.common.ops_models import OpsAlert
from origin.models.common.security_event_models import SecurityAction, SecurityEvent
from origin.services import turnstile
from origin.tests.test_base import BaseAPITestCase

SIGNIN = "/api/v2/user/signin/"
SIGNUP = "/api/v2/user/signup/"
RESET = "/api/v2/user/password-reset/request/"

_ON = {"TURNSTILE_ENFORCE": True, "TURNSTILE_SECRET_KEY": "test-secret"}
_LOCMEM = {
    "default": {
        "BACKEND": "django.core.cache.backends.locmem.LocMemCache",
        "LOCATION": "test-turnstile",
    }
}


def _answer(payload=None, *, status=200, bad_json=False):
    res = mock.Mock()
    res.raise_for_status.side_effect = requests.HTTPError("boom") if status >= 400 else None
    if bad_json:
        res.json.side_effect = ValueError("not json")
    else:
        res.json.return_value = payload
    return res


@override_settings(CACHES=_LOCMEM)
class _Base(BaseAPITestCase):
    def setUp(self):
        super().setUp()
        cache.clear()
        self.addCleanup(cache.clear)
        self.user.is_email_verified = True
        self.user.save(update_fields=["is_email_verified"])
        patcher = mock.patch.object(turnstile.requests, "post")
        self.post = patcher.start()
        self.addCleanup(patcher.stop)
        self.post.return_value = _answer({"success": True})

    def _signin(self, token=None, password="testpass123"):
        body = {"email": "test@example.com", "password": password}
        if token is not None:
            body["turnstile_token"] = token
        return self.client.post(SIGNIN, body, format="json")

    def _signup(self, **extra):
        body = {
            "username": "newperson",
            "email": "fresh@example.com",
            "password": "a-long-enough-pass1",
            "accepted_terms": True,
            **extra,
        }
        return self.client.post(SIGNUP, body, format="json")


class SwitchedOffTests(_Base):
    def test_the_default_asks_for_no_token_and_calls_nobody(self):
        self.assertEqual(self._signin().status_code, 200)
        self.assertEqual(self._signup().status_code, 201)
        self.assertEqual(
            self.client.post(RESET, {"email": "test@example.com"}, format="json").status_code, 200
        )
        self.post.assert_not_called()

    def test_it_takes_both_the_switch_and_the_secret(self):
        for settings_ in (
            {"TURNSTILE_ENFORCE": True, "TURNSTILE_SECRET_KEY": ""},
            {"TURNSTILE_ENFORCE": False, "TURNSTILE_SECRET_KEY": "test-secret"},
        ):
            with self.subTest(settings_), override_settings(**settings_):
                self.assertEqual(self._signin().status_code, 200)
        self.post.assert_not_called()


@override_settings(**_ON)
class EnforcedTests(_Base):
    def _assert_refused(self, res):
        self.assertEqual(res.status_code, 400)
        self.assertEqual(res.json()["code"], "human_check_failed")

    def test_a_good_token_signs_in_and_is_sent_without_the_address(self):
        self.assertEqual(self._signin("tok-1").status_code, 200)
        args, kwargs = self.post.call_args
        self.assertEqual(args[0], turnstile.SITEVERIFY_URL)
        self.assertEqual(kwargs["data"], {"secret": "test-secret", "response": "tok-1"})
        self.assertEqual(kwargs["timeout"], turnstile.TIMEOUT_SECONDS)

    def test_no_token_or_a_malformed_one_is_refused_without_asking_cloudflare(self):
        for body in (None, "", "x" * (turnstile.MAX_TOKEN_LENGTH + 1), 123):
            with self.subTest(body=str(body)[:20]):
                self._assert_refused(self._signin(body))
        self.post.assert_not_called()

    def test_a_refused_token_stops_all_three_endpoints(self):
        self.post.return_value = _answer(
            {"success": False, "error-codes": ["invalid-input-response"]}
        )
        self._assert_refused(self._signin("bad"))
        self._assert_refused(self._signup(turnstile_token="bad"))
        self._assert_refused(
            self.client.post(
                RESET, {"email": "test@example.com", "turnstile_token": "bad"}, format="json"
            )
        )

    def test_a_refusal_creates_nothing_and_never_looks_at_the_password(self):
        self.post.return_value = _answer(
            {"success": False, "error-codes": ["timeout-or-duplicate"]}
        )
        users = type(self.user).objects.count()
        self._signup(turnstile_token="used")
        self.assertEqual(type(self.user).objects.count(), users)
        with mock.patch.object(type(self.user), "check_password") as check:
            self._assert_refused(self._signin("used"))
        check.assert_not_called()
        # Not a password failure: nothing is written down about the address.
        self.assertFalse(SecurityEvent.objects.filter(action=SecurityAction.SIGNIN_FAILED).exists())

    def test_a_wrong_password_with_a_good_token_is_still_401(self):
        self.assertEqual(self._signin("tok", password="nope").status_code, 401)

    def test_it_fails_open_when_cloudflare_cannot_judge(self):
        broken = (
            requests.ConnectionError("down"),
            requests.Timeout("slow"),
        )
        for exc in broken:
            with self.subTest(type(exc).__name__):
                self.post.side_effect = exc
                with self.assertLogs(turnstile.logger, "WARNING") as logs:
                    self.assertEqual(self._signin("tok-secret-1").status_code, 200)
                self.assertNotIn("tok-secret-1", "\n".join(logs.output))
        self.post.side_effect = None
        for answer in (_answer({}, status=500), _answer(bad_json=True), _answer(["not a dict"])):
            self.post.return_value = answer
            with self.assertLogs(turnstile.logger, "WARNING"):
                self.assertEqual(self._signin("tok").status_code, 200)

    def test_our_own_wrong_secret_does_not_lock_everyone_out(self):
        self.post.return_value = _answer(
            {"success": False, "error-codes": ["invalid-input-secret"]}
        )
        with self.assertLogs(turnstile.logger, "ERROR") as logs:
            self.assertEqual(self._signin("tok-secret-2").status_code, 200)
        output = "\n".join(logs.output)
        self.assertIn("invalid-input-secret", output)
        self.assertNotIn("tok-secret-2", output)
        self.assertNotIn("test-secret", output)


@override_settings(**_ON)
class SkippedCheckAlertTests(_Base):
    def test_unreachable_lets_through_and_merges_into_one_counted_incident(self):
        self.post.side_effect = requests.ConnectionError("down")
        self.assertTrue(turnstile.passes("tok"))
        self.assertTrue(turnstile.passes("tok"))
        alert = OpsAlert.objects.get(key="turnstile.unreachable")
        self.assertEqual(alert.occurrences, 2)
        (day,) = alert.detail["counts"].values()
        self.assertEqual(day, {"skipped": 2})

    def test_a_wrong_secret_is_its_own_incident(self):
        self.post.return_value = _answer(
            {"success": False, "error-codes": ["invalid-input-secret"]}
        )
        self.assertTrue(turnstile.passes("tok"))
        self.assertTrue(OpsAlert.objects.filter(key="turnstile.misconfigured").exists())

    def test_a_refused_token_alerts_nobody(self):
        self.post.return_value = _answer(
            {"success": False, "error-codes": ["invalid-input-response"]}
        )
        self.assertFalse(turnstile.passes("tok"))
        self.assertFalse(OpsAlert.objects.exists())
