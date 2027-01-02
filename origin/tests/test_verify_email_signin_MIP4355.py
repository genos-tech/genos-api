"""MIP-4355: the sign-up link signs in the browser that signed up, and no other.

The sign-up gives the browser a secret in an HttpOnly cookie; `POST
/api/v2/user/verify-email/signin/` needs it together with the link.
"""

from datetime import timedelta
from unittest import mock

from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.test import override_settings
from django.utils import timezone
from rest_framework.test import APIClient

from origin.models.common.security_event_models import SecurityAction, SecurityEvent
from origin.services import signup_browser
from origin.tests.test_base import BaseAPITestCase
from origin.tests.test_team_invite import _make_invite

User = get_user_model()

SIGNUP = "/api/v2/user/signup/"
LINK = "/api/v2/user/verify-email/signin/"
PLAIN_LINK = "/api/v2/user/verify-email/"
RESEND = "/api/v2/user/verify-email/resend/"
REFRESH = "/api/v2/user/signin/refresh/"
COOKIE = signup_browser.COOKIE
PASSWORD = "a-long-enough-pass1"


class SignInByLink(BaseAPITestCase):
    def setUp(self):
        super().setUp()
        cache.clear()
        self.mails = []
        for target in (
            "origin.views.common.auth_views._send_verification_email_after_response",
            "origin.views.common.auth_views._send_choose_password_email_after_response",
        ):
            patcher = mock.patch(target, side_effect=lambda user, raw: self.mails.append(raw))
            patcher.start()
            self.addCleanup(patcher.stop)

    # -- helpers ----------------------------------------------------------------------------

    def _sign_up(self, browser, email="ana@example.com", **more):
        return browser.post(
            SIGNUP,
            {
                "username": "Ana",
                "email": email,
                "password": PASSWORD,
                "accepted_terms": True,
                **more,
            },
            format="json",
        )

    def _new_browser_signed_up(self, email="ana@example.com"):
        browser = APIClient()
        answer = self._sign_up(browser, email)
        self.assertEqual(answer.status_code, 201, answer.content)
        return browser, self.mails[-1]

    def _open(self, browser, token, **headers):
        return browser.post(LINK, {"token": token}, format="json", **headers)

    def _signins(self):
        return SecurityEvent.objects.filter(action=SecurityAction.SIGNIN_SUCCEEDED)

    def _assert_verified_without_a_session(self, answer, email="ana@example.com"):
        self.assertEqual(answer.status_code, 200, answer.content)
        self.assertEqual(answer.json(), {"message": "verified"})
        self.assertNotIn("refresh", answer.cookies)
        self.assertTrue(User.objects.with_email(email).get().is_email_verified)
        self.assertFalse(self._signins().exists())

    # -- the browser that signed up ------------------------------------------------------------

    def test_the_link_signs_in_the_browser_that_signed_up(self):
        browser, token = self._new_browser_signed_up()

        answer = self._open(browser, token)

        self.assertEqual(answer.status_code, 200, answer.content)
        user = User.objects.with_email("ana@example.com").get()
        self.assertTrue(user.is_email_verified)
        body = answer.json()
        self.assertEqual(body["message"], "verified")
        self.assertTrue(body["access"])
        self.assertEqual(body["user_id"], str(user.pk))
        self.assertEqual(body["email"], user.email)
        self.assertNotIn("refresh", body)
        self.assertTrue(answer.cookies["refresh"]["httponly"])
        # An ordinary session: it refreshes, and it is in the security log.
        self.assertEqual(browser.post(REFRESH, {}, format="json").status_code, 200)
        event = self._signins().get()
        self.assertEqual(event.metadata["method"], "email_link")
        self.assertEqual(str(event.actor_id), str(user.pk))
        # The secret is used up and taken out of the browser.
        self.assertEqual(answer.cookies[COOKIE].value, "")

    def test_the_signed_in_answer_is_the_sign_in_routes_own(self):
        browser, token = self._new_browser_signed_up()
        by_link = self._open(browser, token).json()
        by_password = (
            APIClient()
            .post(
                "/api/v2/user/signin/",
                {"email": "ana@example.com", "password": PASSWORD},
                format="json",
            )
            .json()
        )
        self.assertEqual(set(by_link) - {"message"}, set(by_password))

    def test_the_cookie_is_http_only_short_lived_and_for_this_route_only(self):
        browser = APIClient()
        cookie = self._sign_up(browser).cookies[COOKIE]
        self.assertTrue(cookie["httponly"])
        self.assertEqual(cookie["path"], LINK)
        self.assertEqual(cookie["max-age"], signup_browser.LIFETIME_SECONDS)
        self.assertLessEqual(signup_browser.LIFETIME_SECONDS, 60 * 60)
        self.assertEqual(cookie["samesite"], "Lax")

    @override_settings(AUTH_COOKIE_SECURE=True)
    def test_the_cookie_is_secure_where_the_session_cookie_is(self):
        self.assertTrue(self._sign_up(APIClient()).cookies[COOKIE]["secure"])

    def test_only_the_hash_of_the_secret_is_kept(self):
        browser = APIClient()
        secret = self._sign_up(browser).cookies[COOKIE].value
        user = User.objects.with_email("ana@example.com").get()
        kept = cache.get(signup_browser._key(user.pk))
        self.assertNotIn(secret, kept)
        self.assertEqual(kept, signup_browser._hash(secret))

    # -- the link alone never signs in --------------------------------------------------------

    def test_another_browser_only_verifies(self):
        _, token = self._new_browser_signed_up()
        self._assert_verified_without_a_session(self._open(APIClient(), token))

    def test_a_made_up_secret_only_verifies(self):
        _, token = self._new_browser_signed_up()
        other = APIClient()
        other.cookies[COOKIE] = "made-up"
        self._assert_verified_without_a_session(self._open(other, token))

    def test_the_secret_of_another_account_only_verifies_and_is_kept(self):
        first, first_token = self._new_browser_signed_up("ana@example.com")
        secret = first.cookies[COOKIE].value
        second, second_token = self._new_browser_signed_up("ben@example.com")

        crossed = self._open(first, second_token)

        self._assert_verified_without_a_session(crossed, "ben@example.com")
        self.assertNotIn(COOKIE, crossed.cookies)
        self.assertEqual(first.cookies[COOKIE].value, secret)
        self.assertIn("access", self._open(first, first_token).json())

    def test_the_plain_link_never_signs_in(self):
        browser, token = self._new_browser_signed_up()
        answer = browser.get(PLAIN_LINK, {"token": token})
        self.assertEqual(answer.status_code, 200)
        self.assertEqual(answer.data, {"message": "verified"})
        self.assertNotIn("refresh", answer.cookies)

    def test_reading_the_route_changes_nothing(self):
        browser, token = self._new_browser_signed_up()
        self.assertEqual(browser.get(LINK, {"token": token}).status_code, 415)  # not JSON
        self.assertFalse(User.objects.with_email("ana@example.com").get().is_email_verified)

    @override_settings(
        CORS_ALLOWED_ORIGINS=["https://app.example.com"], CORS_ALLOW_ALL_ORIGINS=False
    )
    def test_another_site_cannot_send_it_and_the_link_is_not_used(self):
        browser, token = self._new_browser_signed_up()
        for headers in (
            {"HTTP_ORIGIN": "https://elsewhere.example"},
            {"HTTP_ORIGIN": "null"},
            {"HTTP_SEC_FETCH_SITE": "cross-site"},
        ):
            with self.subTest(headers=headers):
                self.assertEqual(self._open(browser, token, **headers).status_code, 403)
        form = browser.post(LINK, {"token": token}, format="multipart")
        self.assertEqual(form.status_code, 415)
        self.assertFalse(User.objects.with_email("ana@example.com").get().is_email_verified)
        self.assertIn(
            "access", self._open(browser, token, HTTP_ORIGIN="https://app.example.com").json()
        )

    # -- once, for a short time ---------------------------------------------------------------

    def test_the_link_works_once(self):
        browser, token = self._new_browser_signed_up()
        secret = browser.cookies[COOKIE].value
        self.assertIn("access", self._open(browser, token).json())

        again = APIClient()
        again.cookies[COOKIE] = secret
        answer = self._open(again, token)

        self.assertEqual(answer.status_code, 400)
        self.assertEqual(answer.data, {"detail": "invalid_or_expired"})
        self.assertNotIn("refresh", answer.cookies)
        self.assertEqual(self._signins().count(), 1)

    def test_a_secret_that_has_run_out_only_verifies(self):
        browser, token = self._new_browser_signed_up()
        user = User.objects.with_email("ana@example.com").get()
        cache.delete(signup_browser._key(user.pk))  # what the cache does after the hour
        self._assert_verified_without_a_session(self._open(browser, token))

    def test_an_expired_link_signs_nobody_in(self):
        browser, token = self._new_browser_signed_up()
        User.objects.with_email("ana@example.com").update(
            email_verification_token_expires_at=timezone.now() - timedelta(seconds=1)
        )
        answer = self._open(browser, token)
        self.assertEqual(answer.status_code, 400)
        self.assertNotIn("refresh", answer.cookies)

    def test_nothing_to_read_is_an_invalid_link(self):
        for body in ({}, {"token": ""}, {"token": 5}, {"token": ["x"]}):
            with self.subTest(body=body):
                self.assertEqual(APIClient().post(LINK, body, format="json").status_code, 400)

    def test_a_cache_that_cannot_be_read_signs_nobody_in(self):
        browser, token = self._new_browser_signed_up()
        with mock.patch.object(signup_browser, "cache") as broken:
            broken.get.side_effect = RuntimeError("down")
            answer = self._open(browser, token)
        self._assert_verified_without_a_session(answer)

    # -- the newest sign-up, and a resent link -------------------------------------------------

    def test_a_resent_link_works_and_the_old_one_does_not(self):
        browser, old = self._new_browser_signed_up()
        self.assertEqual(
            browser.post(RESEND, {"email": "ana@example.com"}, format="json").status_code, 200
        )
        new = self.mails[-1]
        self.assertNotEqual(old, new)

        self.assertEqual(self._open(browser, old).status_code, 400)
        self.assertIn("access", self._open(browser, new).json())

    def test_a_later_sign_up_ends_the_earlier_browsers_secret(self):
        first, old = self._new_browser_signed_up()
        second = APIClient()
        self._sign_up(second)

        self.assertEqual(self._open(first, old).status_code, 400)
        user = User.objects.with_email("ana@example.com").get()
        self.assertIsNone(cache.get(signup_browser._key(user.pk)))
        # The mail of the later sign-up asks for a password: no verification link to open.
        self.assertFalse(user.has_usable_password())
        for browser in (first, second):
            self.assertEqual(self._open(browser, self.mails[-1]).status_code, 400)
        self.assertFalse(self._signins().exists())

    def test_a_password_that_was_taken_away_signs_nobody_in(self):
        browser, token = self._new_browser_signed_up()
        user = User.objects.with_email("ana@example.com").get()
        user.set_unusable_password()
        user.save(update_fields=["password"])
        self._assert_verified_without_a_session(self._open(browser, token))

    # -- the answer to a sign-up says nothing about the address --------------------------------

    def _shape(self, answer):
        cookie = answer.cookies[COOKIE]
        return (
            answer.status_code,
            sorted(answer.json()),
            answer.json()["message"],
            sorted(answer.cookies),
            {name: cookie[name] for name in ("path", "max-age", "samesite", "httponly", "secure")},
            len(cookie.value),
        )

    def test_the_answer_is_the_same_whether_or_not_the_address_is_taken(self):
        new = self._shape(self._sign_up(APIClient(), "new@example.com"))
        User.objects.create_user(
            username="Done", email="done@example.com", password=PASSWORD, is_email_verified=True
        )
        self._sign_up(APIClient(), "waiting@example.com")
        for email in ("done@example.com", "waiting@example.com"):
            with self.subTest(email=email):
                self.assertEqual(self._shape(self._sign_up(APIClient(), email)), new)

    def test_a_verified_account_gets_no_session_this_way(self):
        user = User.objects.create_user(
            username="Done", email="done@example.com", password=PASSWORD, is_email_verified=True
        )
        browser = APIClient()
        self._sign_up(browser, "done@example.com")
        self.assertIsNone(cache.get(signup_browser._key(user.pk)))

        # Even with a link and a secret that fit, as if both had been left over.
        raw = "left-over"
        user.email_verification_token_hash = signup_browser._hash(raw)
        user.email_verification_token_expires_at = timezone.now() + timedelta(hours=1)
        user.save()
        cache.set(signup_browser._key(user.pk), signup_browser._hash(browser.cookies[COOKIE].value))
        answer = self._open(browser, raw)

        self.assertEqual(answer.status_code, 400)
        self.assertNotIn("refresh", answer.cookies)
        self.assertFalse(self._signins().exists())

    def test_a_browser_that_is_signed_in_stays_who_it_was(self):
        User.objects.create_user(
            username="Done", email="done@example.com", password=PASSWORD, is_email_verified=True
        )
        browser, token = self._new_browser_signed_up()
        browser.post(
            "/api/v2/user/signin/",
            {"email": "done@example.com", "password": PASSWORD},
            format="json",
        )
        signed_in_as = browser.cookies["refresh"].value
        sign_ins = self._signins().count()

        answer = self._open(browser, token)

        self.assertEqual(answer.json(), {"message": "verified"})
        self.assertNotIn("refresh", answer.cookies)
        self.assertEqual(self._signins().count(), sign_ins)
        self.assertEqual(browser.cookies["refresh"].value, signed_in_as)

    def test_a_dead_session_cookie_does_not_stand_in_the_way(self):
        browser, token = self._new_browser_signed_up()
        browser.cookies["refresh"] = "not-a-token"
        self.assertIn("access", self._open(browser, token).json())

    def test_a_demo_or_switched_off_account_gets_no_session(self):
        for field, value in (("is_demo", True), ("is_active", False)):
            with self.subTest(field=field):
                email = f"{field}@example.com"
                browser, token = self._new_browser_signed_up(email)
                User.objects.with_email(email).update(**{field: value})
                self._assert_verified_without_a_session(self._open(browser, token), email)

    def test_a_demo_visit_in_the_same_browser_does_not_stand_in_the_way(self):
        browser, token = self._new_browser_signed_up()
        with mock.patch("origin.services.demo_seeder.kick_off_demo_reindex"):
            demo = browser.post("/api/v2/user/demo/", {"lang": "en"}, format="json")
        self.assertIn("refresh", demo.cookies)

        self.assertEqual(self._open(browser, token).json()["email"], "ana@example.com")

    def test_an_account_with_a_second_step_gets_no_session(self):
        browser, token = self._new_browser_signed_up()
        with mock.patch("origin.services.mfa.is_enabled", return_value=True):
            answer = self._open(browser, token)
        self._assert_verified_without_a_session(answer)

    def test_a_cache_that_answers_nothing_signs_nobody_in(self):
        # What the production cache does when it cannot be reached: no error, no value.
        browser, token = self._new_browser_signed_up()
        with mock.patch.object(signup_browser, "cache") as silent:
            silent.get.return_value = None
            answer = self._open(browser, token)
        self._assert_verified_without_a_session(answer)

    # -- the other ways in work as before ------------------------------------------------------

    def test_an_invited_sign_up_signs_in_at_once_and_gets_no_secret(self):
        _, raw = _make_invite(self.team, "invited@example.com", inviter=self.user)
        answer = self._sign_up(APIClient(), "invited@example.com", invite_token=raw)
        self.assertEqual(answer.json()["message"], "invite_signup_complete")
        self.assertIn("refresh", answer.cookies)
        self.assertNotIn(COOKIE, answer.cookies)
