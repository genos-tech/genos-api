"""Push endpoints are limited to known push services (MIP-2886)."""

from unittest import mock

from django.core.cache import cache
from django.test import SimpleTestCase, override_settings

from origin.models.common.notification_models import PushSubscription
from origin.services import webpush_sender
from origin.services.credential_revocation import end_all_credentials
from origin.services.push_endpoints import is_allowed_push_endpoint

from .test_base import BaseAPITestCase
from .test_end_sessions_MIP3093 import Device
from .test_mfa import MfaBase

URL = "/api/v2/user/push-subscriptions/"
ACCEPTED = (
    "https://fcm.googleapis.com/fcm/send/abc",
    "https://updates.push.services.mozilla.com/wpush/v2/abc",
    "https://wns2-par02p.notify.windows.com/w/?token=abc",
    "https://web.push.apple.com/abc",
    "https://FCM.Googleapis.com./fcm/send/abc",
)
REFUSED = (
    "http://fcm.googleapis.com/fcm/send/abc",
    "https://fcm.googleapis.com:444/abc",
    "https://user@fcm.googleapis.com/abc",
    "https://fcm.googleapis.com.example.com/abc",
    "https://notfcm.googleapis.com/abc",
    "https://notify.windows.com/abc",
    "https://example.com\\@fcm.googleapis.com/abc",
    "https://example.com/?https://fcm.googleapis.com",
    "https://fcm.googleapis.com/a b",
    "https://[::1]/abc",
    "https://[/abc",
    "https:///abc",
    "",
    None,
)


class PushEndpointRuleTests(SimpleTestCase):
    def test_known_services_are_accepted(self):
        for url in ACCEPTED:
            with self.subTest(url=url):
                self.assertTrue(is_allowed_push_endpoint(url))

    def test_everything_else_is_refused(self):
        for url in REFUSED:
            with self.subTest(url=url):
                self.assertFalse(is_allowed_push_endpoint(url))

    @override_settings(WEBPUSH_ALLOWED_HOSTS=["http://localhost:9999", "push.example.test"])
    def test_the_setting_adds_hosts_and_local_origins(self):
        self.assertTrue(is_allowed_push_endpoint("http://localhost:9999/x"))
        self.assertTrue(is_allowed_push_endpoint("https://push.example.test/x"))
        self.assertFalse(is_allowed_push_endpoint("http://localhost:9998/x"))
        self.assertFalse(is_allowed_push_endpoint("http://push.example.test/x"))

    def test_redirects_are_not_followed(self):
        with mock.patch("requests.Session.request") as request:
            webpush_sender._PushSession().post("https://fcm.googleapis.com/x", data=b"d", timeout=1)
        self.assertIs(request.call_args.kwargs["allow_redirects"], False)


class PushEndpointAccessTests(BaseAPITestCase):
    def post(self, endpoint):
        self.authenticate(self.user)
        return self.client.post(
            URL, {"endpoint": endpoint, "p256dh": "p", "auth": "a"}, format="json"
        )

    def test_subscribe_accepts_only_known_services(self):
        self.assertEqual(self.post(ACCEPTED[0]).status_code, 204)
        self.assertEqual(self.post("https://example.com/x").status_code, 400)
        self.assertEqual(PushSubscription.objects.count(), 1)

    @override_settings(WEBPUSH_VAPID_PRIVATE_KEY="private", WEBPUSH_VAPID_PUBLIC_KEY="public")
    def test_a_stored_row_with_another_host_is_not_sent_and_is_deactivated(self):
        endpoint = "https://example.com/stored"
        row = PushSubscription.objects.create(
            user=self.user, endpoint=endpoint, p256dh="p", auth="a"
        )
        with (
            mock.patch("pywebpush.webpush") as send,
            mock.patch.object(webpush_sender, "close_old_connections"),
        ):
            webpush_sender.send_web_push(
                subscription_id=row.pk, endpoint=endpoint, p256dh="p", auth="a", payload={}
            )
        send.assert_not_called()
        row.refresh_from_db()
        self.assertFalse(row.is_active)


class PushEndsWithTheSignInTests(MfaBase):
    """A browser gets pushes only for as long as the sign-in it registered in."""

    def setUp(self):
        super().setUp()
        self.here, self.there = Device(self), Device(self)
        self.theirs = Device(self, self.user2)
        for name, device in (("here", self.here), ("there", self.there), ("theirs", self.theirs)):
            self.register(device, name)

    def register(self, device, name):
        device.act()
        res = self.client.post(
            URL,
            {"endpoint": f"https://web.push.apple.com/{name}", "p256dh": "p", "auth": "a"},
            format="json",
        )
        self.assertEqual(res.status_code, 204)

    def left(self):
        rows = PushSubscription.objects.values_list("endpoint", flat=True)
        return {url.rsplit("/", 1)[1] for url in rows}

    def test_a_sign_out_ends_the_pushes_of_that_browser_only(self):
        self.here.sign_out()
        self.assertEqual(self.left(), {"there", "theirs"})

    def test_no_browser_is_added_to_a_sign_in_that_has_ended(self):
        self.here.sign_out()
        self.here.act()  # its access token still has some minutes
        res = self.client.post(
            URL,
            {"endpoint": "https://web.push.apple.com/late", "p256dh": "p", "auth": "a"},
            format="json",
        )
        self.assertEqual(res.status_code, 403)
        self.assertEqual(self.left(), {"there", "theirs"})

    def test_a_sign_out_after_a_renewal_ends_them_too(self):
        self.assertEqual(self.here.renew(), 200)
        self.here.sign_out()
        self.assertEqual(self.left(), {"there", "theirs"})

    def test_a_replayed_refresh_token_ends_the_pushes_of_that_sign_in(self):
        old = self.here.refresh
        self.assertEqual(self.here.renew(), 200)
        cache.clear()  # the short window in which the old one is still taken is over
        self.here.refresh = old
        self.assertEqual(self.here.renew(), 403)
        self.assertEqual(self.left(), {"there", "theirs"})

    def test_turning_two_factor_on_keeps_only_this_browser(self):
        self.here.act()
        self.setup()
        self.assertEqual(self.enable(self.code()).status_code, 200)
        self.assertEqual(self.left(), {"here", "theirs"})

    def test_what_ends_every_credential_ends_every_push(self):
        end_all_credentials(self.user, by="password_reset")
        self.assertEqual(self.left(), {"theirs"})

    def test_a_browser_that_changes_hands_belongs_to_the_newest_sign_in(self):
        self.register(self.theirs, "here")
        self.here.sign_out()
        self.assertEqual(self.left(), {"here", "there", "theirs"})

    def test_a_sign_out_goes_through_when_the_rows_cannot_be_removed(self):
        with mock.patch.object(PushSubscription.objects, "filter", side_effect=RuntimeError):
            self.assertLess(self.here.sign_out(), 300)
        self.assertEqual(self.here.renew(), 403)
