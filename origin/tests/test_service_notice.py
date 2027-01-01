"""`send_service_notice`: one notice to every real account, once (MIP-4062)."""

import html
import re
from io import StringIO
from unittest import mock

import requests
from anymail.exceptions import AnymailInvalidAddress, AnymailRequestsAPIError
from django.core import mail
from django.core.mail import EmailMultiAlternatives
from django.core.management import call_command
from django.core.management.base import CommandError
from django.template.loader import render_to_string
from django.test import TestCase, override_settings
from urllib3.exceptions import MaxRetryError, NewConnectionError, ReadTimeoutError

from origin.management.commands import send_service_notice
from origin.models.common.notification_models import (
    EmailSuppression,
    NotificationPreference,
)
from origin.models.common.service_notice_models import ServiceNoticeDelivery
from origin.models.common.team_models import TeamMaster
from origin.models.common.user_models import CustomUser
from origin.services import email_suppression, service_notice

KEY = "sample-notice"
SAMPLE = service_notice.Notice(subject="お知らせ / A notice", template_base="sample_notice")
# The templates of the notice the tests send: none is registered in the code.
TEMPLATES = [
    {
        "BACKEND": "django.template.backends.django.DjangoTemplates",
        "OPTIONS": {
            "loaders": [
                (
                    "django.template.loaders.locmem.Loader",
                    {
                        "emails/sample_notice.txt": "日本語の本文\n\nThe English text.\n",
                        "emails/sample_notice.html": "<p>日本語の本文</p><p>The English text.</p>",
                    },
                )
            ]
        },
    }
]
_SEND = EmailMultiAlternatives.send


def make(address, **fields):
    fields.setdefault("is_email_verified", True)
    return CustomUser.objects.create_user(
        email=address, username=address.split("@")[0], password=None, **fields
    )


def run(*args):
    out = StringIO()
    call_command("send_service_notice", KEY, *args, stdout=out)
    return out.getvalue()


def failing(address, status):
    """`EmailMultiAlternatives.send` that fails for `address` with the given HTTP status."""

    def send(message, fail_silently=False):
        if message.to == [address]:
            exc = AnymailRequestsAPIError(f"refused {address}")
            exc.status_code = status
            raise exc
        return _SEND(message, fail_silently)

    return mock.patch.object(EmailMultiAlternatives, "send", send)


def as_anymail(err):
    """What Anymail raises when `requests` itself fails: both classes, chained."""
    cls = type("AnymailRequestsAPIError", (AnymailRequestsAPIError, type(err)), {})
    exc = cls("Error posting to the provider")
    exc.__cause__ = err
    return exc


def refused_connection():
    reason = NewConnectionError(None, "name does not resolve")
    return as_anymail(requests.ConnectionError(MaxRetryError(None, "/emails", reason)))


def read_timeout():
    return as_anymail(requests.ReadTimeout(ReadTimeoutError(None, "/emails", "timed out")))


def recipients():
    return sorted(m.to[0] for m in mail.outbox)


@override_settings(TEMPLATES=TEMPLATES)
@mock.patch.dict(service_notice.NOTICES, {KEY: SAMPLE})
@mock.patch.object(service_notice.time, "sleep", lambda _s: None)
# The test run's mail backend is the in-memory one, which the command refuses.
@mock.patch.object(send_service_notice, "_NO_SEND_BACKENDS", {"console"})
class SendServiceNoticeTests(TestCase):
    def setUp(self):
        self.ann = make("ann@acme.co.jp")
        self.ben = make("ben@acme.co.jp", language="ja")

    def test_dry_run_counts_and_writes_nothing(self):
        out = run()
        self.assertIn("Would send: 2", out)
        self.assertNotIn("@", out)
        self.assertEqual(mail.outbox, [])
        self.assertFalse(ServiceNoticeDelivery.objects.exists())

    def test_apply_mails_each_person_once_however_often_it_runs(self):
        self.assertIn("sent: 2", run("--apply"))
        second = run("--apply")
        self.assertIn("sent: 0", second)
        self.assertIn("left out, already sent: 2", second)
        self.assertEqual(recipients(), ["ann@acme.co.jp", "ben@acme.co.jp"])
        self.assertEqual(ServiceNoticeDelivery.objects.filter(ts_sent__isnull=False).count(), 2)

    def test_the_mail_holds_the_text_and_nothing_to_unsubscribe(self):
        run("--apply")
        message = mail.outbox[0]
        self.assertEqual(message.subject, SAMPLE.subject)
        self.assertIn("日本語の本文", message.body)
        self.assertIn("The English text.", message.body)
        self.assertNotIn("List-Unsubscribe", message.extra_headers)

    def test_accounts_that_are_not_real_people_are_left_out(self):
        make("demo@acme.co.jp", is_demo=True)
        make("bot@acme.co.jp", is_system_user=True)
        make("internal@acme.co.jp", is_internal=True)
        reviewer = make("reviewer@acme.co.jp")
        TeamMaster.objects.create(
            team_name="Sample", team_email="s@acme.co.jp", owner=reviewer, is_demo=True
        )
        make("gone@acme.co.jp", is_deleted=True)
        make("off@acme.co.jp", is_active=False)
        make("typo@acme.co.jp", is_email_verified=False)
        make("github-1@noemail.local")
        make("deleted-1@deleted.invalid")
        out = run("--apply")
        self.assertEqual(recipients(), ["ann@acme.co.jp", "ben@acme.co.jp"])
        for line in (
            "demo: 1",
            "system: 1",
            "test or internal: 2",
            "deleted or deactivated: 2",
            "email never verified: 1",
            "no real address: 2",
        ):
            self.assertIn(f"left out, {line}", out)

    def test_a_bounced_address_is_left_out_but_mail_settings_are_not_asked(self):
        email_suppression.suppress("ann@acme.co.jp", EmailSuppression.REASON_BOUNCE)
        NotificationPreference.objects.update_or_create(
            user=self.ben, defaults={"email_enabled": False}
        )
        run("--apply")
        self.assertEqual(recipients(), ["ben@acme.co.jp"])

    def test_a_refused_mail_does_not_stop_the_rest_and_is_tried_again(self):
        with failing("ann@acme.co.jp", 422), self.assertLogs(service_notice.logger) as logs:
            out = StringIO()
            with self.assertRaises(CommandError):
                call_command("send_service_notice", KEY, "--apply", stdout=out)
        self.assertIn("sent: 1", out.getvalue())
        self.assertIn("failed (run again to retry): 1", out.getvalue())
        self.assertNotIn("@", out.getvalue() + "".join(logs.output))
        self.assertIn("sent: 1", run("--apply"))
        self.assertEqual(recipients(), ["ann@acme.co.jp", "ben@acme.co.jp"])

    def test_a_mail_with_no_answer_is_never_sent_again(self):
        with failing("ann@acme.co.jp", None), self.assertLogs(service_notice.logger):
            with self.assertRaises(CommandError):
                run("--apply")
        out = run("--apply")
        self.assertIn("sent: 0", out)
        self.assertIn("no answer from the provider (not sent again): 1", out)
        self.assertEqual(recipients(), ["ben@acme.co.jp"])

    def test_too_many_requests_is_waited_out(self):
        calls = []

        def send(message, fail_silently=False):
            calls.append(message.to[0])
            if len(calls) == 1:
                exc = AnymailRequestsAPIError("slow down")
                exc.status_code = 429
                raise exc
            return _SEND(message, fail_silently)

        with mock.patch.object(EmailMultiAlternatives, "send", send):
            self.assertIn("sent: 2", run("--apply"))
        self.assertEqual(len(calls), 3)

    def test_an_outage_stops_the_run_and_leaves_the_rest_for_later(self):
        for n in range(6):
            make(f"p{n}@acme.co.jp")
        with mock.patch.object(EmailMultiAlternatives, "send", side_effect=OSError("down")):
            with self.assertLogs(service_notice.logger):
                result = service_notice.run(KEY, apply=True, sleep=lambda _s: None)
        self.assertTrue(result.stopped)
        self.assertEqual(result.unknown, 5)
        self.assertEqual(ServiceNoticeDelivery.objects.count(), 5)
        self.assertIn("sent: 3", run("--apply"))

    def test_a_mail_that_certainly_never_left_is_tried_again(self):
        for error in (refused_connection(), AnymailInvalidAddress("bad sender")):
            with mock.patch.object(EmailMultiAlternatives, "send", side_effect=error):
                with self.assertLogs(service_notice.logger):
                    result = service_notice.run(KEY, apply=True, sleep=lambda _s: None)
            self.assertEqual((result.failed, result.unknown), (2, 0))
            self.assertFalse(ServiceNoticeDelivery.objects.exists())
        self.assertIn("sent: 2", run("--apply"))

    def test_a_read_timeout_may_have_gone_out(self):
        with mock.patch.object(EmailMultiAlternatives, "send", side_effect=read_timeout()):
            with self.assertLogs(service_notice.logger):
                result = service_notice.run(KEY, apply=True, sleep=lambda _s: None)
        self.assertEqual((result.failed, result.unknown), (0, 2))

    def test_a_bad_key_stops_the_run_and_bad_addresses_do_not(self):
        for n in range(6):
            make(f"p{n}@acme.co.jp")
        for status, tried, stopped in ((401, 5, True), (422, 8, False)):
            error = AnymailRequestsAPIError("refused")
            error.status_code = status
            with mock.patch.object(EmailMultiAlternatives, "send", side_effect=error) as send:
                with self.assertLogs(service_notice.logger):
                    result = service_notice.run(KEY, apply=True, sleep=lambda _s: None)
            self.assertEqual((send.call_count, result.stopped), (tried, stopped))

    def test_an_account_closed_during_the_run_is_not_mailed(self):
        later = list(CustomUser.objects.order_by("pk").values_list("pk", flat=True))[1:]

        def send(message, fail_silently=False):
            CustomUser.objects.filter(pk__in=later).update(is_deleted=True)
            return _SEND(message, fail_silently)

        with mock.patch.object(EmailMultiAlternatives, "send", send):
            result = service_notice.run(KEY, apply=True, sleep=lambda _s: None)
        self.assertEqual((result.sent, len(mail.outbox)), (1, 1))

    def test_the_same_address_under_a_new_account_is_not_mailed_again(self):
        run("--apply")
        CustomUser.objects.filter(pk=self.ann.pk).delete()
        make("ann@acme.co.jp")
        self.assertIn("sent: 0", run("--apply"))

    def test_mails_are_spaced(self):
        waits = []
        service_notice.run(KEY, apply=True, per_second=4, sleep=waits.append)
        self.assertEqual(waits, [0.25])

    @override_settings(EMAIL_BACKEND="django.core.mail.backends.console.EmailBackend")
    def test_apply_refuses_a_shell_that_cannot_send(self):
        with self.assertRaises(CommandError):
            run("--apply")
        self.assertFalse(ServiceNoticeDelivery.objects.exists())


class RegisteredNoticeTests(TestCase):
    def test_the_terms_notice_sent_by_hand_cannot_be_sent(self):
        self.assertNotIn("terms-2027-01", service_notice.NOTICES)
        for args in (("terms-2027-01",), ("terms-2027-01", "--apply")):
            with self.assertRaises(CommandError):
                call_command("send_service_notice", *args, stdout=StringIO())
        self.assertEqual(mail.outbox, [])
        self.assertFalse(ServiceNoticeDelivery.objects.exists())

    def test_the_html_part_of_each_notice_says_what_its_text_part_says(self):
        def words(text):
            return "".join(re.sub(r"-{10,}", "", text).split())

        for key, notice in service_notice.NOTICES.items():
            with self.subTest(key=key):
                page = render_to_string(f"emails/{notice.template_base}.html", {})
                body = page[page.index("<body") :]
                self.assertEqual(
                    words(html.unescape(re.sub(r"<[^>]+>", "", body))),
                    words(render_to_string(f"emails/{notice.template_base}.txt", {})),
                )
