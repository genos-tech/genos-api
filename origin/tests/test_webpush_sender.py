"""What a push service's refusal does to the stored subscription."""

from unittest import mock

from django.test import override_settings
from pywebpush import WebPushException

from origin.models.common.notification_models import PushSubscription
from origin.services import webpush_sender
from origin.tests.test_base import BaseAPITestCase

FCM = "https://fcm.googleapis.com/fcm/send/secret-token"
APPLE = "https://web.push.apple.com/secret-token"
MOZILLA = "https://updates.push.services.mozilla.com/wpush/v2/secret-token"
FCM_OTHER_KEY = (
    "the VAPID credentials in the authorization header do not correspond to the "
    "credentials used to create the subscriptions.\n"
)


@override_settings(WEBPUSH_VAPID_PRIVATE_KEY="private", WEBPUSH_VAPID_PUBLIC_KEY="public")
class RefusedSubscriptionTests(BaseAPITestCase):
    def send(self, endpoint, status_code, body=""):
        sub = PushSubscription.objects.create(
            user=self.user2, endpoint=endpoint, p256dh="p", auth="a"
        )
        refusal = WebPushException(
            "Push failed", response=mock.Mock(status_code=status_code, text=body)
        )
        with (
            mock.patch("pywebpush.webpush", side_effect=refusal),
            # The sender closes its thread's connection; here that is the test's.
            mock.patch.object(webpush_sender, "close_old_connections"),
            self.assertLogs(webpush_sender.logger, "INFO") as logs,
        ):
            webpush_sender.send_web_push(
                subscription_id=sub.pk, endpoint=endpoint, p256dh="p", auth="a", payload={}
            )
        self.assertNotIn("secret-token", "".join(logs.output))
        row = PushSubscription.objects.filter(pk=sub.pk).first()
        if row:
            row.delete()
        state = "deleted" if row is None else ("active" if row.is_active else "inactive")
        return state, "".join(logs.output)

    def test_gone_endpoint_is_deleted(self):
        for status_code in (404, 410):
            self.assertEqual(self.send(FCM, status_code)[0], "deleted")

    def test_answer_naming_another_key_deactivates(self):
        self.assertEqual(self.send(FCM, 403, FCM_OTHER_KEY)[0], "inactive")
        self.assertEqual(self.send(APPLE, 400, '{"reason":"VapidPkHashMismatch"}')[0], "inactive")

    def test_other_refusals_leave_the_row_active(self):
        for endpoint, status_code, body in (
            (FCM, 403, ""),
            (FCM, 400, "UnauthorizedRegistration"),
            (APPLE, 403, '{"reason":"BadJwtToken"}'),
            (APPLE, 400, '{"reason":"BadWebPushTopic"}'),
            (MOZILLA, 401, '{"errno":109,"message":"x"}'),
            (MOZILLA, 403, FCM_OTHER_KEY),
            (FCM, 429, ""),
            (FCM, 500, "<html>"),
        ):
            with self.subTest(endpoint=endpoint, status=status_code, body=body):
                self.assertEqual(self.send(endpoint, status_code, body)[0], "active")

    def test_warning_carries_host_and_code_only(self):
        _, log = self.send(APPLE, 403, '{"reason":"BadJwtToken","detail":"private words"}')
        self.assertIn("host=web.push.apple.com reason=BadJwtToken", log)
        self.assertNotIn("private words", log)
