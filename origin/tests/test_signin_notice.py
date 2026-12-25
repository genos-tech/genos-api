"""The mail for a sign-in from a browser not seen before (MIP-3834)."""

from datetime import timedelta
from unittest import mock

from django.core import mail
from django.core.cache import cache
from django.test import SimpleTestCase, override_settings
from django.urls import reverse
from django.utils import timezone
from rest_framework.test import APIClient

from origin.models.common.known_browser_models import KnownBrowser
from origin.models.common.user_models import CustomUser
from origin.services import credential_alert, signin_notice
from origin.services.account_deletion import delete_account
from origin.services.housekeeping_prune import known_browsers
from origin.tests.test_mfa import PASSWORD, MfaBase

CHROME = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 Chrome/140.0 Safari/537.36"
)
FIREFOX = "Mozilla/5.0 (Windows NT 10.0; Win64; x64; rv:140.0) Gecko/20100101 Firefox/140.0"


@override_settings(FRONTEND_BASE_URL="https://app.test")
class SignInNoticeTests(MfaBase):
    def setUp(self):
        super().setUp()
        cache.clear()
        self.addCleanup(cache.clear)
        spawn = mock.patch.object(credential_alert, "_spawn", lambda job: job())
        spawn.start()
        self.addCleanup(spawn.stop)
        mail.outbox = []

    def sign_in(self, browser=None, *, agent=CHROME, address="192.0.2.1"):
        browser = browser or APIClient()
        with self.captureOnCommitCallbacks(execute=True):
            res = browser.post(
                "/api/v2/user/signin/",
                {"email": "test@example.com", "password": PASSWORD},
                format="json",
                HTTP_USER_AGENT=agent,
                REMOTE_ADDR=address,
            )
        self.assertEqual(res.status_code, 200)
        return browser, res

    def test_the_first_browser_is_known_without_a_mail_and_stays_known(self):
        browser, res = self.sign_in()
        cookie = res.cookies[signin_notice.COOKIE]
        self.assertTrue(cookie["httponly"])
        self.assertEqual(cookie["max-age"], 400 * 24 * 3600)
        self.sign_in(browser)
        self.sign_in(browser, agent=FIREFOX, address="198.51.100.7")
        self.assertEqual(mail.outbox, [])
        row = KnownBrowser.objects.get()
        self.assertNotIn(cookie.value, (row.token_hash, str(row.pk)))

    def test_an_account_older_than_the_list_is_told_of_its_next_sign_in(self):
        self.sign_in()
        KnownBrowser.objects.all().delete()
        self.sign_in(agent=FIREFOX, address="198.51.100.7")
        self.assertEqual(len(mail.outbox), 1)

    def test_a_cache_that_is_down_costs_no_mail(self):
        self.sign_in()
        with mock.patch.object(signin_notice.cache, "add", return_value=None):
            self.sign_in(agent=FIREFOX, address="198.51.100.7")
        self.assertEqual(len(mail.outbox), 1)

    def test_another_browser_is_told_once(self):
        self.sign_in()
        other, _res = self.sign_in(agent=FIREFOX, address="198.51.100.7")
        (sent,) = mail.outbox
        self.assertEqual(sent.to, ["test@example.com"])
        self.assertIn("New sign-in", sent.subject)
        self.assertIn("Windows · Firefox", sent.body)
        self.assertIn("https://app.test/signin", sent.body)
        self.assertNotIn("198.51.100.7", sent.body)
        self.sign_in(other, agent=FIREFOX, address="198.51.100.7")
        self.assertEqual(len(mail.outbox), 1)

    def test_a_browser_without_cookies_is_told_once_a_day(self):
        self.sign_in()
        for last in range(2, 5):
            self.sign_in(agent=FIREFOX, address="198.51.100.7")
        self.assertEqual(len(mail.outbox), 1)
        # Another place, or another kind of browser, is another sign-in to know about.
        self.sign_in(agent=FIREFOX, address="203.0.113.9")
        self.sign_in(agent=CHROME, address="203.0.113.9")
        self.assertEqual(len(mail.outbox), 3)

    def test_a_browser_is_known_to_each_account_alone(self):
        shared, _res = self.sign_in()
        KnownBrowser.objects.create(
            user=self.user2, token_hash="0" * 64, ts_last_seen_at=timezone.now()
        )
        with self.captureOnCommitCallbacks(execute=True):
            shared.post(
                "/api/v2/user/signin/",
                {"email": self.user2.email, "password": "otherpass123"},
                format="json",
            )
        self.assertEqual([m.to for m in mail.outbox], [[self.user2.email]])

    def test_a_forged_cookie_value_is_replaced(self):
        self.sign_in()
        browser = APIClient()
        browser.cookies[signin_notice.COOKIE] = "x"
        _browser, res = self.sign_in(browser, agent=FIREFOX)
        self.assertRegex(res.cookies[signin_notice.COOKIE].value, r"^[A-Za-z0-9_-]{43}$")
        self.assertEqual(len(mail.outbox), 1)

    def test_two_step_sign_in_tells_after_the_code_not_before(self):
        self.sign_in()
        self.turn_on()
        mail.outbox = []
        browser = APIClient()
        _browser, res = self.sign_in(browser, agent=FIREFOX)
        self.assertNotIn(signin_notice.COOKIE, res.cookies)
        self.assertEqual(mail.outbox, [])
        with self.captureOnCommitCallbacks(execute=True):
            done = browser.post(
                reverse("signin_mfa"),
                {"mfa_token": res.json()["mfa_token"], "code": self.code()},
                format="json",
                HTTP_USER_AGENT=FIREFOX,
            )
        self.assertEqual(done.status_code, 200, done.content)
        self.assertEqual(len(mail.outbox), 1)

    def test_a_sign_in_goes_through_when_the_notice_fails(self):
        with (
            mock.patch.object(signin_notice, "_see", side_effect=RuntimeError),
            self.assertLogs("origin.services.signin_notice", "ERROR"),
        ):
            self.sign_in()

    def test_the_rows_go_with_the_account_and_after_their_time(self):
        KnownBrowser.objects.create(
            user=self.user2, token_hash="0" * 64, ts_last_seen_at=timezone.now()
        )
        later = timezone.now() + timedelta(days=signin_notice.KEEP_DAYS + 1)
        self.assertEqual(known_browsers(timezone.now()).count(), 0)
        self.assertEqual(known_browsers(later).count(), 1)
        delete_account(self.user2)
        self.assertFalse(KnownBrowser.objects.exists())


class NoticeTextTests(SimpleTestCase):
    def test_every_language_renders_both_mails(self):
        for lang in signin_notice.LOCALES:
            for kind in (signin_notice.SIGNIN, signin_notice.EXPORT):
                for password in (True, False):
                    with self.subTest(lang=lang, kind=kind, password=password):
                        user = CustomUser(username="Jo", language=lang)
                        user.set_password("x") if password else user.set_unusable_password()
                        message = signin_notice.build_message(
                            user, kind, browser="Mac · Chrome", moment=timezone.now()
                        )
                        text = message["subject"] + "".join(message["context"].values())
                        self.assertNotIn("{", text)
                        self.assertIn("Mac · Chrome", text)
                        self.assertIn("signin" if password else "support@", text)
