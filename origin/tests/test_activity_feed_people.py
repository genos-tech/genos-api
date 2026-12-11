"""The activity feed reads each person once, with only the columns it sends (MIP-3071).

It joined the actor and the message's sender into every row, whole: one user object per row, whose
encrypted fields were decrypted again each time.
"""

from __future__ import annotations

import json

from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.db import connection
from django.test.utils import CaptureQueriesContext
from rest_framework.renderers import JSONRenderer

from origin.models.chat.unified_models import Activity, ActivityType
from origin.serializers.chat.unified_serializers import ActivitySerializer
from origin.tests.test_activity_feed_tombstone import URL, FeedBase

User = get_user_model()


class ActivityFeedPeopleTests(FeedBase):
    def setUp(self):
        super().setUp()
        self.chat = self.group_chat(self.user, self.user2)

    def _add_rows(self, count):
        for _ in range(count):
            n = User.objects.count()
            person = User.objects.create_user(
                username=f"actor{n}", email=f"actor{n}@example.com", password="pw-12345-pw"
            )
            User.objects.filter(pk=person.pk).update(
                profile_image_file_name=f"{n}.png", current_location="Somewhere"
            )
            row = self.activity(self.chat, text=f"hello {n}")
            Activity.objects.filter(pk=row.pk).update(actor=person)
            type(row.message).objects.filter(pk=row.message_id).update(sender=person)
            # A row with no message and one with no actor, as the feed has them.
            Activity.objects.create(
                team=self.team,
                recipient=self.user,
                actor=person,
                activity_type=ActivityType.AI_APP,
                surface_type=10,
                meta={"kind": "write", "count": 1},
            )
            Activity.objects.create(
                team=self.team,
                recipient=self.user,
                actor=None,
                activity_type=ActivityType.AI_APP,
                surface_type=10,
                meta={},
            )

    def _measure(self):
        cache.clear()
        with CaptureQueriesContext(connection) as ctx:
            res = self.client.get(URL, {"team_id": str(self.team.team_id), "read_state": "1"})
        self.assertEqual(res.status_code, 200, res.content[:300])
        return res.json(), [q["sql"] for q in ctx.captured_queries]

    def test_the_rows_say_what_whole_rows_say_for_the_same_queries(self):
        self._add_rows(2)
        _, few = self._measure()
        self._add_rows(4)
        data, many = self._measure()

        self.assertEqual(len(data["activities"]), 18)
        self.assertEqual(len(few), len(many), "queries grow with the rows")
        whole = Activity.objects.filter(recipient=self.user).order_by("-ts_created_at", "-id")
        expected = json.loads(JSONRenderer().render(ActivitySerializer(whole, many=True).data))
        self.assertEqual(data["activities"], expected)

    def test_the_ids_are_the_rows_ids_newest_first(self):
        self._add_rows(2)
        read = Activity.objects.filter(recipient=self.user).order_by("-ts_created_at", "-id")
        Activity.objects.filter(pk=read[0].pk).update(is_read=True)
        data, _ = self._measure()
        self.assertEqual(data["ids"], [str(row.id) for row in read])
        self.assertEqual(data["unread_ids"], [str(row.id) for row in read if not row.is_read])

    def test_people_are_not_read_whole(self):
        self._add_rows(1)
        _, sqls = self._measure()
        page = [sql for sql in sqls if '"origin_activity"."meta"' in sql]
        self.assertTrue(page)
        self.assertFalse([sql for sql in page if '"origin_customuser"' in sql])
        prefetched = [
            sql
            for sql in sqls
            if 'FROM "origin_customuser" WHERE ("origin_customuser"."id") IN' in sql
        ]
        self.assertEqual(len(prefetched), 2)  # actors, senders
        for sql in prefetched:
            self.assertNotIn('"origin_customuser"."current_location"', sql)
            self.assertNotIn('"origin_customuser"."password"', sql)
