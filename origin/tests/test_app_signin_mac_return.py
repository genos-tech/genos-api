"""The Mac app's return over https (MIP-4061): off, offered, and required. Windows, Linux and the
phone keep their own address forms in every one of them."""

from django.test import override_settings

from origin.models.common.app_signin_models import AppSignInUsedTicket
from origin.services import app_signin
from origin.tests.app_signin_client import DESKTOP, PHONE, Attempt
from origin.tests.test_app_signin import BASE, FRONTEND, SETTINGS, _Base, _query

HTTPS = "https://genosai.dev/oauth/app/return"
MAC = {"HTTP_USER_AGENT": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/605.1.15"}
WINDOWS = {"HTTP_USER_AGENT": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)"}
LINUX = {"HTTP_USER_AGENT": "Mozilla/5.0 (X11; Linux x86_64)"}
OVER_HTTPS = {**DESKTOP, "redirect_uri": HTTPS}


@override_settings(**SETTINGS)
class _Mac(_Base):
    def offered(self):
        return self.app.get(f"{BASE}/return-address/")

    def browse(self, attempt, browser_is):
        return self.browser.get(f"{BASE}/google/start/", attempt.start_params(), **browser_is)

    def assertStarted(self, response):
        self.assertEqual(response.status_code, 302)
        self.assertIn(app_signin.BIND_COOKIE, response.cookies)

    def assertToldToUpdate(self, response):
        self.assertEqual(response["Location"], f"{FRONTEND}/oauth/app?error=update_mac_app")
        self.assertNotIn(app_signin.BIND_COOKIE, response.cookies)

    def assertNotStarted(self, response):
        self.assertEqual(response["Location"], f"{FRONTEND}/oauth/app?error=app_request_invalid")
        self.assertNotIn(app_signin.BIND_COOKIE, response.cookies)


class OffTests(_Mac):
    def test_off_is_the_default(self):
        response = self.offered()
        self.assertEqual((response.status_code, response.data), (200, {"mac": None, "phone": None}))
        self.assertEqual(response["Cache-Control"], "no-store")

    def test_off_the_https_address_is_not_accepted(self):
        self.assertNotStarted(self.browse(Attempt(OVER_HTTPS), MAC))

    def test_off_a_mac_uses_the_address_form_as_before(self):
        self.assertStarted(self.browse(Attempt(), MAC))

    @override_settings(APP_SIGNIN_MAC_RETURN="yes please")
    def test_an_unknown_value_is_off(self):
        self.assertEqual(self.offered().data, {"mac": None, "phone": None})
        self.assertNotStarted(self.browse(Attempt(OVER_HTTPS), MAC))


@override_settings(APP_SIGNIN_MAC_RETURN="on")
class OfferedTests(_Mac):
    def test_the_address_is_named_to_anyone(self):
        self.assertEqual(self.offered().data, {"mac": HTTPS, "phone": None})

    def test_a_sign_in_returns_over_https_and_opens_a_session(self):
        attempt = Attempt(OVER_HTTPS)
        self.reach_page(attempt)
        url = self.decide().data["url"]
        self.assertTrue(url.startswith(f"{HTTPS}?"), url)
        response = self.exchange(attempt, attempt.read_return(url)["code"])
        self.assertEqual(response.status_code, 200)
        self.assertIn("refresh", response.cookies)

    def test_the_code_of_one_address_is_not_taken_with_the_other(self):
        attempt = Attempt(OVER_HTTPS)
        _, code = self.get_code(attempt)
        self.assertRefused(
            self.exchange(attempt, code, redirect_uri=DESKTOP["redirect_uri"]),
        )

    def test_cancel_returns_over_https_too(self):
        attempt = Attempt(OVER_HTTPS)
        self.reach_page(attempt)
        url = self.decide(allow=False).data["url"]
        self.assertEqual(attempt.read_return(url), {"error": "access_denied"})

    def test_only_the_exact_address_and_only_the_desktop_app(self):
        for params in (
            {"redirect_uri": f"{HTTPS}/"},
            {"redirect_uri": f"{HTTPS}?x=1"},
            {"redirect_uri": "https://genosai.dev.evil.example/oauth/app/return"},
            {"redirect_uri": "http://genosai.dev/oauth/app/return"},
            {"client_id": "phone", "redirect_uri": HTTPS},
        ):
            with self.subTest(params=params):
                self.assertNotStarted(self.start(Attempt(), **params))

    def test_an_older_mac_app_still_signs_in(self):
        self.assertStarted(self.browse(Attempt(), MAC))

    @override_settings(APP_BROWSER_SIGNIN_ENABLED=False)
    def test_the_route_is_404_while_app_sign_ins_are_off(self):
        self.assertEqual(self.offered().status_code, 404)


@override_settings(APP_SIGNIN_MAC_RETURN="required")
class RequiredTests(_Mac):
    def test_a_mac_browser_is_not_sent_back_to_the_address_form(self):
        self.assertToldToUpdate(self.browse(Attempt(), MAC))

    def test_a_mac_app_that_uses_https_signs_in(self):
        self.assertEqual(self.offered().data, {"mac": HTTPS, "phone": None})
        self.assertStarted(self.browse(Attempt(OVER_HTTPS), MAC))

    def test_windows_and_linux_keep_the_address_form(self):
        for browser_is in (WINDOWS, LINUX):
            with self.subTest(browser_is=browser_is):
                self.assertStarted(self.browse(Attempt(), browser_is))

    def test_the_phone_is_not_judged_by_this(self):
        response = self.browse(Attempt(PHONE), MAC)
        self.assertNotIn("update_mac_app", response["Location"])

    def test_a_connect_from_an_older_mac_app_is_refused_and_its_link_not_spent(self):
        self.app.force_authenticate(self.user)
        link = self.app.post(
            f"{BASE}/google/connect/", Attempt().start_params(), format="json"
        ).data["url"]
        path, query = f"{BASE}/google/start/", _query(link)
        self.assertToldToUpdate(self.browser.get(path, query, **MAC))
        self.assertEqual(AppSignInUsedTicket.objects.count(), 0)

    def test_a_connect_over_https_starts(self):
        self.app.force_authenticate(self.user)
        link = self.app.post(
            f"{BASE}/google/connect/", Attempt(OVER_HTTPS).start_params(), format="json"
        ).data["url"]
        response = self.browser.get(f"{BASE}/google/start/", _query(link), **MAC)
        self.assertStarted(response)
