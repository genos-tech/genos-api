"""MIP-3052: clients that open the app together claim a scheduled to-do's day, and exactly one wins.

Real commits from several threads (each its own database connection), so these are not inside
the usual wrapping transaction. A claim that read the cursor first and wrote it after would let
two threads both read "not done today"; the conditional UPDATE does not.
"""

import threading
import time
from datetime import timedelta

from django.contrib.auth import get_user_model
from django.db import connection, transaction
from django.urls import reverse
from django.utils import timezone
from rest_framework.test import APIClient
from rest_framework_simplejwt.tokens import RefreshToken

from origin.models.chat.todo_models import ToDoItem, ToDoSchedule
from origin.models.common.team_models import TeamMaster, TeamMembers
from origin.services.todo_schedule_claims import claim_day
from origin.tests.transaction_support import CheapFlushTransactionTestCase

User = get_user_model()

CLIENTS = 8


class TodoScheduleClaimRaceTests(CheapFlushTransactionTestCase):
    def setUp(self):
        super().setUp()
        self.user = User.objects.create_user(
            username="racer", email="racer@example.com", password="testpass123"
        )
        self.team = TeamMaster.objects.create(
            team_name="Race Team", team_email="race@example.com", owner=self.user
        )
        TeamMembers.objects.create(team=self.team, attendee=self.user)
        self.today = timezone.now().date()
        self.schedule = ToDoSchedule.objects.create(
            team=self.team,
            user=self.user,
            title="standup",
            rrule="RRULE:FREQ=DAILY",
            start_date=self.today - timedelta(days=30),
        )

    def _together(self, work):
        """Run `work(i)` on CLIENTS threads released at the same moment; return what each gave."""
        barrier = threading.Barrier(CLIENTS)
        out, errors = [None] * CLIENTS, []

        def run(i):
            try:
                barrier.wait()
                out[i] = work(i)
            except Exception as e:  # noqa: BLE001
                errors.append(e)
            finally:
                connection.close()

        threads = [threading.Thread(target=run, args=(i,)) for i in range(CLIENTS)]
        [t.start() for t in threads]
        [t.join() for t in threads]
        self.assertEqual(errors, [])
        return out

    def test_a_claim_made_while_another_is_still_uncommitted_loses_once_that_one_commits(self):
        """Deterministic: the first claim is held open (its UPDATE done, not committed) while the
        second runs. A claim that READ the cursor first would see it unset (the first is not
        visible yet) and win as well; the conditional UPDATE waits for the first's row lock,
        then finds the cursor already at the day and changes nothing."""
        first_claimed, may_commit = threading.Event(), threading.Event()
        result = {}

        def first():
            try:
                with transaction.atomic():
                    result["first"] = claim_day(self.schedule.schedule_id, self.user.id, self.today)
                    first_claimed.set()
                    may_commit.wait(10)
            finally:
                connection.close()

        def second():
            try:
                first_claimed.wait(10)
                result["second"] = claim_day(self.schedule.schedule_id, self.user.id, self.today)
            finally:
                connection.close()

        threads = [threading.Thread(target=first), threading.Thread(target=second)]
        [t.start() for t in threads]
        first_claimed.wait(10)
        time.sleep(0.5)  # the second is now waiting on the first's row lock (or has already read)
        may_commit.set()
        [t.join() for t in threads]
        self.assertEqual(result, {"first": True, "second": False})

    def test_clients_claiming_the_same_day_together_produce_exactly_one_winner(self):
        wins = self._together(
            lambda i: claim_day(self.schedule.schedule_id, self.user.id, self.today)
        )
        self.assertEqual(wins.count(True), 1)
        self.schedule.refresh_from_db()
        self.assertEqual(self.schedule.last_materialized_date, self.today)

    def test_clients_that_create_the_item_only_when_they_win_leave_one_item(self):
        # The whole client step, as `materializeDueSchedules` does it: claim, then create.
        token = str(RefreshToken.for_user(self.user).access_token)
        claim_url = reverse("todo_schedule_claim", args=[self.schedule.schedule_id])

        def client_opens_the_app(i):
            api = APIClient()
            api.credentials(HTTP_AUTHORIZATION=f"Bearer {token}")
            res = api.post(claim_url, {"date": self.today.isoformat()}, format="json")
            assert res.status_code == 200, res.content
            if not res.json()["claimed"]:
                return False
            made = api.post(
                "/api/v2/todo/items/",
                {
                    "team_id": str(self.team.team_id),
                    "local_date": self.today.isoformat(),
                    "title": self.schedule.title,
                },
                format="json",
            )
            assert made.status_code == 201, made.content
            return True

        created = self._together(client_opens_the_app)
        self.assertEqual(created.count(True), 1)
        self.assertEqual(ToDoItem.objects.filter(title="standup").count(), 1)

    def test_clients_asking_the_server_to_create_it_together_leave_one_item(self):
        token = str(RefreshToken.for_user(self.user).access_token)
        claim_url = reverse("todo_schedule_claim", args=[self.schedule.schedule_id])

        def client_opens_the_app(i):
            api = APIClient()
            api.credentials(HTTP_AUTHORIZATION=f"Bearer {token}")
            body = {"date": self.today.isoformat(), "create_item": True}
            res = api.post(claim_url, body, format="json")
            assert res.status_code == 200, res.content
            return res.json()["item"] is not None

        created = self._together(client_opens_the_app)
        self.assertEqual(created.count(True), 1)
        self.assertEqual(ToDoItem.objects.filter(title="standup").count(), 1)
