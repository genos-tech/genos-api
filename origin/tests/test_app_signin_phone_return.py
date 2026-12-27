"""The phone app's return over https (MIP-4112): off, offered, and required. Its switch is its own:
the Mac app's changes nothing here, and this one changes nothing for the desktop apps."""

from django.test import override_settings

from origin.models.common.app_signin_models import AppSignInUsedTicket
from origin.services import app_signin
from origin.tests.app_signin_client import DESKTOP, PHONE, Attempt
from origin.tests.test_app_signin import BASE, FRONTEND, SETTINGS, _Base, _query

HTTPS = "https://genosai.dev/oauth/app/return"
IPHONE = {"HTTP_USER_AGENT": "Mozilla/5.0 (iPhone; CPU iPhone OS 18_7 like Mac OS X)"}
MAC = {"HTTP_USER_AGENT": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/605.1.15"}
WINDOWS = {"HTTP_USER_AGENT": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)"}
OVER_HTTPS = {**PHONE, "redirect_uri": HTTPS}


@override_settings(**{**SETTINGS, "APP_SESSION_ENABLED": True})
class _Phone(_Base):
    def offered(self):
        return self.app.get(f"{BASE}/return-address/").data

    def browse(self, attempt, browser_is=IPHONE):
        return self.browser.get(f"{BASE}/google/start/", attempt.start_params(), **browser_is)

    def assertStarted(self, response):
        self.assertEqual(response.status_code, 302)
        self.assertIn(app_signin.BIND_COOKIE, response.cookies)

    def assertStopped(self, response, reason):
        self.assertEqual(response["Location"], f"{FRONTEND}/oauth/app?error={reason}")
        self.assertNotIn(app_signin.BIND_COOKIE, response.cookies)


class OffTests(_Phone):
    def test_off_is_the_default_and_nothing_changes(self):
        self.assertEqual(self.offered(), {"mac": None, "phone": None})
        self.assertStopped(self.browse(Attempt(OVER_HTTPS)), "app_request_invalid")
        self.assertStarted(self.browse(Attempt(PHONE)))

    @override_settings(APP_SIGNIN_PHONE_RETURN="yes please")
    def test_an_unknown_value_is_off(self):
        self.assertEqual(self.offered(), {"mac": None, "phone": None})
        self.assertStopped(self.browse(Attempt(OVER_HTTPS)), "app_request_invalid")

    @override_settings(APP_SIGNIN_MAC_RETURN="required")
    def test_the_mac_switch_is_not_the_phones(self):
        self.assertEqual(self.offered(), {"mac": HTTPS, "phone": None})
        self.assertStopped(self.browse(Attempt(OVER_HTTPS)), "app_request_invalid")
        self.assertStarted(self.browse(Attempt(PHONE), MAC))


@override_settings(APP_SIGNIN_PHONE_RETURN="on")
class OfferedTests(_Phone):
    def test_the_address_is_named_for_the_phone_only(self):
        self.assertEqual(self.offered(), {"mac": None, "phone": HTTPS})
        attempt = Attempt({**DESKTOP, "redirect_uri": HTTPS})
        self.assertStopped(self.browse(attempt, MAC), "app_request_invalid")

    def test_a_sign_in_returns_over_https_and_opens_an_app_session(self):
        attempt = Attempt(OVER_HTTPS)
        self.reach_page(attempt)
        url = self.decide().data["url"]
        self.assertTrue(url.startswith(f"{HTTPS}?"), url)
        response = self.exchange(attempt, attempt.read_return(url)["code"], origin=None)
        self.assertEqual(response.status_code, 200)
        self.assertIn("renewal_token", response.data)
        self.assertNotIn("refresh", response.cookies)

    def test_a_web_page_cannot_swap_the_code(self):
        attempt = Attempt(OVER_HTTPS)
        _, code = self.get_code(attempt)
        self.assertEqual(self.exchange(attempt, code, origin=FRONTEND).status_code, 403)

    def test_the_code_of_one_address_is_not_taken_with_the_other(self):
        attempt = Attempt(OVER_HTTPS)
        _, code = self.get_code(attempt)
        self.assertRefused(
            self.exchange(attempt, code, origin=None, redirect_uri=PHONE["redirect_uri"])
        )

    def test_the_two_apps_share_the_address_and_not_the_code(self):
        attempt = Attempt(OVER_HTTPS)
        _, code = self.get_code(attempt)
        self.assertRefused(self.exchange(attempt, code, client_id=DESKTOP["client_id"]))

    def test_cancel_returns_over_https_too(self):
        attempt = Attempt(OVER_HTTPS)
        self.reach_page(attempt)
        url = self.decide(allow=False).data["url"]
        self.assertEqual(attempt.read_return(url), {"error": "access_denied"})

    def test_only_the_exact_address(self):
        for uri in (
            f"{HTTPS}/",
            f"{HTTPS}?x=1",
            "https://genosai.dev.evil.example/oauth/app/return",
            "http://genosai.dev/oauth/app/return",
        ):
            with self.subTest(uri=uri):
                response = self.start(Attempt(PHONE), redirect_uri=uri)
                self.assertStopped(response, "app_request_invalid")

    def test_a_build_already_on_a_phone_still_signs_in(self):
        self.assertStarted(self.browse(Attempt(PHONE)))


@override_settings(APP_SIGNIN_PHONE_RETURN="required")
class RequiredTests(_Phone):
    def test_the_old_address_form_is_refused_in_every_browser(self):
        for browser_is in (IPHONE, MAC, WINDOWS, {}):
            with self.subTest(browser_is=browser_is):
                self.assertStopped(self.browse(Attempt(PHONE), browser_is), "update_phone_app")

    def test_the_https_return_signs_in(self):
        self.assertEqual(self.offered(), {"mac": None, "phone": HTTPS})
        self.assertStarted(self.browse(Attempt(OVER_HTTPS)))

    def test_the_desktop_app_is_not_judged_by_this(self):
        for browser_is in (MAC, WINDOWS):
            with self.subTest(browser_is=browser_is):
                self.assertStarted(self.browse(Attempt(), browser_is))

    def test_a_connect_from_an_older_app_is_refused_and_its_link_not_spent(self):
        self.app.force_authenticate(self.user)
        link = self.app.post(
            f"{BASE}/google/connect/", Attempt(PHONE).start_params(), format="json"
        ).data["url"]
        response = self.browser.get(f"{BASE}/google/start/", _query(link), **IPHONE)
        self.assertStopped(response, "update_phone_app")
        self.assertEqual(AppSignInUsedTicket.objects.count(), 0)
