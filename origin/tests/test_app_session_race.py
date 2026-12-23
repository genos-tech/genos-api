"""Renewals of one phone session at the same moment, on several connections (MIP-3484)."""

import threading
from datetime import timedelta

from django.contrib.auth import get_user_model
from django.db import connection, transaction
from django.utils import timezone
from rest_framework_simplejwt.tokens import AccessToken

from origin.models.common.app_session_models import AppSession
from origin.services import app_sessions
from origin.tests.transaction_support import CheapFlushTransactionTestCase

THREADS = 6


class AppSessionRaceTests(CheapFlushTransactionTestCase):
    def setUp(self):
        app_sessions._noted.clear()
        self.user = get_user_model().objects.create_user(
            username="Person", email="person@example.com", password=None
        )
        self.token = app_sessions.start(self.user, client_id="phone").renewal_token

    def _together(self, work):
        barrier = threading.Barrier(THREADS)
        results = []

        def run():
            try:
                connection.ensure_connection()
                barrier.wait(timeout=10)
                results.append(work())
            except (app_sessions.SessionOver, app_sessions.TryAgain) as answer:
                results.append(answer)
            finally:
                connection.close()

        threads = [threading.Thread(target=run) for _ in range(THREADS)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=30)
        self.assertEqual(len(results), THREADS)
        return results

    def test_every_copy_is_answered_and_the_one_that_arrives_counts(self):
        """The same request sent several times. The app gets one of the answers."""
        results = self._together(lambda: app_sessions.renew(self.token))
        tokens = [r.renewal_token for r in results if isinstance(r, app_sessions.Tokens)]
        self.assertEqual(len(set(tokens)), THREADS)
        session = AppSession.objects.get()
        self.assertEqual(session.generation, THREADS + 1)
        kept = [t for t in tokens if app_sessions._generation_of(session, t)]
        self.assertEqual(len(kept), app_sessions.MAX_SUCCESSORS)
        self.assertIsInstance(app_sessions.renew(kept[0]), app_sessions.Tokens)
        with self.assertRaises(app_sessions.SessionOver):
            app_sessions.renew(kept[1])

    def test_an_end_and_renewals_leave_no_session(self):
        app_sessions.renew(self.token)

        def work():
            app_sessions.end(self.token)
            return app_sessions.renew(self.token)

        results = self._together(work)
        self.assertTrue(all(isinstance(r, app_sessions.SessionOver) for r in results))
        self.assertEqual(AppSession.objects.count(), 0)

    def test_a_used_token_sent_many_times_is_reported_once(self):
        second = app_sessions.renew(self.token).renewal_token
        app_sessions.renew(second)
        AppSession.objects.update(ts_replaced_at=timezone.now() - timedelta(minutes=2))
        results = self._together(lambda: app_sessions.renew(self.token))
        self.assertEqual(sum(r.person is not None for r in results), 1)

    def test_noting_does_not_wait_for_a_row_somebody_else_has_locked(self):
        """Deleting an account, for one, locks the rows of its phones."""
        access = AccessToken(app_sessions.renew(self.token).access)
        locked, release = threading.Event(), threading.Event()

        def hold():
            try:
                with transaction.atomic():
                    list(AppSession.objects.select_for_update())
                    locked.set()
                    release.wait(timeout=30)
            finally:
                connection.close()

        holder = threading.Thread(target=hold)
        holder.start()
        try:
            self.assertTrue(locked.wait(timeout=30))
            with transaction.atomic(), connection.cursor() as cursor:
                cursor.execute("SET LOCAL lock_timeout = '2s'")  # a wait would be an error
                with self.assertNoLogs(app_sessions.logger):
                    app_sessions.note_delivered(access, self.user)
            self.assertEqual(len(AppSession.objects.get().successors), 1)
        finally:
            release.set()
            holder.join(timeout=30)
        # Not remembered as done while it was not: the next request does it.
        app_sessions.note_delivered(access, self.user)
        self.assertEqual(AppSession.objects.get().successors, [])
