"""MIP-2842: `todo/groups/` can answer with recent and still-open groups only."""

from datetime import timedelta

from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from origin.models.chat.todo_models import ToDoGroup, ToDoItem

from .test_base import BaseAPITestCase

GROUPS = "/api/v2/todo/groups/"


class RecentWindowTests(BaseAPITestCase):
    def setUp(self):
        super().setUp()
        self.authenticate(self.user)
        self.today = timezone.localdate()

    def group(self, days_ago, *items, user=None):
        group = ToDoGroup.objects.create(
            team=self.team,
            user=user or self.user,
            local_date=self.today - timedelta(days=days_ago),
        )
        for done_days_ago in items:  # None: still open
            done = done_days_ago is not None
            ToDoItem.objects.create(
                group=group,
                title="t",
                is_completed=done,
                ts_completed_at=(timezone.now() - timedelta(days=done_days_ago) if done else None),
            )
        return group.group_id

    def get(self, expect=200, **params):
        res = self.client.get(GROUPS, {"team_id": str(self.team.team_id), **params})
        self.assertEqual(res.status_code, expect, res.content)
        return res.data

    def test_without_the_new_parameters_the_answer_is_the_same_bare_list(self):
        ids = [self.group(1, 1), self.group(200, 200)]
        self.assertEqual([g["groupId"] for g in self.get()], ids)

    def test_recent_open_and_lately_completed_groups_are_kept(self):
        recent = self.group(30, 30)
        old_open = self.group(90, 90, None)  # an open item keeps the whole group
        old_done_today = self.group(100, 0)
        self.group(120, 120, 119)  # left out
        self.group(200)  # empty, left out
        self.group(500, None)  # past the look-back, as before
        self.group(150, 150, user=self.user2)  # another person's: never counted

        data = self.get(recent_days=30)
        self.assertEqual([g["groupId"] for g in data["groups"]], [recent, old_open, old_done_today])
        self.assertEqual(len(data["groups"][1]["items"]), 2)
        self.assertEqual(data["older"], {"groups": 2, "items": 2})
        self.assertEqual(data["fullSince"], (self.today - timedelta(days=30)).isoformat())
        self.assertEqual(data["from"], (self.today - timedelta(days=365)).isoformat())

    def test_full_since_walks_back_until_nothing_is_left_out(self):
        self.group(1, 1)
        self.group(120, 120)
        since = (self.today - timedelta(days=121)).isoformat()
        data = self.get(full_since=since, recent_days=1)
        self.assertEqual(data["fullSince"], since)
        self.assertEqual(data["older"], {"groups": 0, "items": 0})
        self.assertEqual([g["groupId"] for g in data["groups"]], [g["groupId"] for g in self.get()])

    def test_unusable_values_are_refused(self):
        for params in (
            {"recent_days": "0"},
            {"recent_days": "x"},
            {"recent_days": "366"},
            {"full_since": "yesterday"},
            {"full_since": ""},
        ):
            self.get(expect=400, **params)

    def test_queries_do_not_grow_with_groups(self):
        def count():
            with CaptureQueriesContext(connection) as ctx:
                self.get(recent_days=30)
            return len(ctx.captured_queries)

        self.group(1, None)
        self.group(90, 90)
        few = count()
        for day in range(2, 12):
            self.group(day, None)
            self.group(90 + day, 90 + day)
        self.assertEqual(count(), few)
