"""What a signed-in person's own apps read, and the operator's alert (MIP-3813)."""

import tempfile
from pathlib import Path
from unittest import mock

from django.core.cache import cache
from django.test import RequestFactory, override_settings
from django_redis.exceptions import ConnectionInterrupted
from rest_framework_simplejwt.tokens import RefreshToken

from origin.models.common.ops_models import OpsAlert
from origin.models.common.security_event_models import SecurityEvent
from origin.models.note.common_note_models import NotePermissionMaster
from origin.models.note.personal_note_models import PersonalNoteMaster
from origin.services import session_read_volume
from origin.tests.media_support import remove_media_root
from origin.tests.test_base import BaseAPITestCase

ME = "/api/v2/user/me/"
HIGH = {
    "SECURITY_SESSION_CALLS_PER_HOUR": 0,
    "SECURITY_SESSION_CALLS_PER_DAY": 0,
    "SECURITY_SESSION_MB_PER_HOUR": 0,
    "SECURITY_SESSION_MB_PER_DAY": 0,
}
_MEDIA_ROOT = tempfile.mkdtemp(prefix="test-session-read-")


class SessionReadVolumeTests(BaseAPITestCase):
    def setUp(self):
        super().setUp()
        cache.clear()
        self.addCleanup(cache.clear)
        session_read_volume._waiting.clear()
        self.addCleanup(session_read_volume._waiting.clear)
        # Written at once, so that a test sees every request; the waiting has a test of its own.
        at_once = mock.patch.object(session_read_volume, "FLUSH_SECONDS", 0)
        at_once.start()
        self.addCleanup(at_once.stop)

    def read(self, times=1, user=None):
        self.authenticate(user or self.user)
        for _ in range(times):
            self.assertEqual(self.client.get(ME).status_code, 200)

    def alerts(self):
        return list(OpsAlert.objects.filter(key__startswith="security:alert.read_volume"))

    @override_settings(**{**HIGH, "SECURITY_SESSION_CALLS_PER_HOUR": 5})
    def test_a_loop_over_the_apps_addresses_alerts_the_operator_once(self):
        self.read(4)
        self.assertEqual(self.alerts(), [])
        self.read(8)
        (alert,) = self.alerts()
        self.assertEqual(alert.key, f"security:alert.read_volume.session:user:{self.user.pk}")
        self.assertEqual(alert.occurrences, 1)
        self.assertIn("signed-in session", alert.summary)
        # The person's own log and the answers stay as they were.
        self.assertFalse(SecurityEvent.objects.filter(action="alert.read_volume").exists())

    @override_settings(**{**HIGH, "SECURITY_SESSION_MB_PER_DAY": 3})
    def test_the_size_counts_too(self):
        request = RequestFactory().get(ME)
        request.user = self.user
        session_read_volume.note(request, 2_000_000)
        self.assertEqual(self.alerts(), [])
        session_read_volume.note(request, 1_500_000)
        self.assertEqual(len(self.alerts()), 1)

    def test_a_busy_hour_and_a_reconnect_alert_nobody(self):
        request = mock.Mock(user=self.user, path=ME)
        for _ in range(3_000):
            session_read_volume.note(request, 40_000)
        self.assertEqual(self.alerts(), [])

    @override_settings(**{**HIGH, "SECURITY_SESSION_CALLS_PER_HOUR": 3})
    def test_each_person_is_counted_alone_and_a_stranger_not_at_all(self):
        self.read(2)
        self.read(2, self.user2)
        self.unauthenticate()
        for _ in range(5):
            self.client.get("/api/v2/health/")
        self.assertEqual(self.alerts(), [])

    def test_one_write_for_all_that_is_read_in_a_few_seconds(self):
        with (
            mock.patch.object(session_read_volume, "FLUSH_SECONDS", 5),
            mock.patch.object(session_read_volume.time, "monotonic") as clock,
            mock.patch.object(session_read_volume, "_judge") as judge,
        ):
            request = mock.Mock(user=self.user, path=ME)
            for second in (0, 1, 2, 5, 6):
                clock.return_value = 100 + second
                session_read_volume.note(request, 10)
        judge.assert_called_once_with(request, str(self.user.pk), 4, 40)

    def test_requests_work_while_the_cache_is_down(self):
        with (
            mock.patch(
                "origin.services.credential_guard.record_windows",
                side_effect=ConnectionInterrupted(connection=None),
            ),
            self.assertLogs("origin.services.session_read_volume", "ERROR"),
        ):
            self.read(2)
        self.assertEqual(self.alerts(), [])


@override_settings(MEDIA_ROOT=_MEDIA_ROOT)
class FileDownloadReadVolumeTests(BaseAPITestCase):
    """A protected file under `/media/` is counted like any other answer to the person."""

    BODY = b"x" * 1234

    @classmethod
    def tearDownClass(cls):
        super().tearDownClass()
        remove_media_root(_MEDIA_ROOT)

    def setUp(self):
        super().setUp()
        cache.clear()
        self.addCleanup(cache.clear)
        session_read_volume._waiting.clear()
        self.addCleanup(session_read_volume._waiting.clear)
        at_once = mock.patch.object(session_read_volume, "FLUSH_SECONDS", 0)
        at_once.start()
        self.addCleanup(at_once.stop)
        note = PersonalNoteMaster.objects.create(owner=self.user, team=self.team, title="Mine")
        NotePermissionMaster.objects.create(
            team=self.team, user=self.user, note_id=note.note_id, note_type=1, role_id=1
        )
        self.file = self.write(f"notes/personal/{note.note_id}/quarterly-plan.pdf")

    def write(self, relpath):
        target = Path(_MEDIA_ROOT) / relpath
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(self.BODY)
        return f"/media/{relpath}"

    def sign_in_by_cookie(self, user=None):
        """As a browser `<img>` or a download does."""
        self.client.credentials()
        self.client.cookies["refresh"] = str(RefreshToken.for_user(user or self.user))

    def download(self, url, status=200, **headers):
        response = self.client.get(url, **headers)
        self.assertEqual(response.status_code, status)
        if response.streaming:
            b"".join(response.streaming_content)
        return response

    def counted(self, *downloads):
        """(person, calls, bytes) of each write the counter made."""
        with mock.patch.object(session_read_volume, "_judge") as judge:
            for url, status, headers in downloads:
                self.download(url, status, **headers)
        return [call.args[1:] for call in judge.call_args_list]

    def test_a_download_counts_one_call_and_its_size(self):
        me = (str(self.user.pk), 1, len(self.BODY))
        self.sign_in_by_cookie()
        self.assertEqual(self.counted((self.file, 200, {})), [me])
        self.client.cookies.clear()
        self.authenticate(self.user)
        self.assertEqual(self.counted((self.file, 200, {})), [me])

    def test_the_answer_still_varies_by_cookie(self):
        self.sign_in_by_cookie()
        self.assertIn("Cookie", self.download(self.file)["Vary"])

    def test_what_is_not_sent_is_not_counted(self):
        avatar = self.write("user_profiles/u1/avatar.png")
        self.assertEqual(self.counted((self.file, 401, {}), (avatar, 200, {})), [])
        self.sign_in_by_cookie(self.user2)
        self.assertEqual(self.counted((self.file, 404, {})), [])
        self.sign_in_by_cookie()
        last_modified = self.download(self.file)["Last-Modified"]
        unchanged = {"HTTP_IF_MODIFIED_SINCE": last_modified}
        self.assertEqual(self.counted((self.file, 304, unchanged)), [])

    @override_settings(**{**HIGH, "SECURITY_SESSION_CALLS_PER_HOUR": 3})
    def test_downloading_in_a_loop_alerts_once_and_names_no_file(self):
        self.sign_in_by_cookie()
        for _ in range(6):
            self.download(self.file)
        (alert,) = OpsAlert.objects.filter(key__startswith="security:alert.read_volume")
        self.assertEqual(alert.key, f"security:alert.read_volume.session:user:{self.user.pk}")
        self.assertEqual(alert.detail["source"], "app")
        self.assertEqual(alert.detail["path"], "/media/")
        self.assertNotIn("quarterly-plan", f"{alert.summary} {alert.detail}")
