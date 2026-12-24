"""Push endpoints are limited to known push services (MIP-2886)."""

from unittest import mock

from django.test import SimpleTestCase, override_settings

from origin.models.common.notification_models import PushSubscription
from origin.services import webpush_sender
from origin.services.push_endpoints import is_allowed_push_endpoint

from .test_base import BaseAPITestCase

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
