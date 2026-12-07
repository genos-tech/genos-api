"""What one bootstrap call costs (MIP-2998), and that its rate limits count as they did.

The parts' limits are counted in one cache call per limit. These pin the number of calls, that the
totals and the refused parts are the ones counting one by one gives, and that the queries do not grow
with the number of items.
"""

import datetime
import time
from types import SimpleNamespace
from unittest import mock

from django.core.cache import cache
from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.utils import timezone
from django_redis.exceptions import ConnectionInterrupted

from origin.models.chat.todo_models import ToDoCategory, ToDoGroup, ToDoItem, ToDoItemReminder
from origin.models.chat.unified_models import (
    Channel,
    ChannelKind,
    ChannelMember,
    Flag,
    Message,
    MessageReminder,
    Pin,
)
from origin.models.common.mention_group_models import MentionGroupMaster, MentionGroupMembers
from origin.models.task.milestone_models import MilestoneFavorite, MilestoneMaster
from origin.services import throttles
from origin.services.throttles import UserBurstThrottle, UserSustainedThrottle, WindowRateThrottle
from origin.tests.cross_team_fixtures import CrossTeamTestCase

URL = "/api/v2/bootstrap/"


class _BootstrapCase(CrossTeamTestCase):
    def setUp(self):
        super().setUp()
        cache.clear()
        self.addCleanup(cache.clear)
        self.addCleanup(setattr, throttles, "_down_until", 0.0)
        # Mid-minute and mid-hour, so no test straddles a limit's window (as test_throttles does).
        self.now = time.time() // 3600 * 3600 + 1830
        clock = SimpleNamespace(time=lambda: self.now, monotonic=time.monotonic)
        patcher = mock.patch.object(throttles, "time", clock)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.authenticate(self.a_owner)

    def urls(self):
        res = self.client.get(
            URL, {"team_id": str(self.team_a.team_id), "project_id": self.project.project_id}
        )
        self.assertEqual(res.status_code, 200)
        return [part["url"] for part in res.json()["parts"]]

    def spent(self, throttle_class):
        throttle = throttle_class()
        window = int(self.now // throttle.duration)
        return cache.get(throttle._key(self.a_owner, window))


class BootstrapRateLimitTests(_BootstrapCase):
    def hits(self):
        """The cost of every counting call the request makes."""
        calls = []
        real = WindowRateThrottle._hit

        def spy(throttle, key, cost):
            calls.append((throttle.scope, cost))
            return real(throttle, key, cost)

        with mock.patch.object(WindowRateThrottle, "_hit", spy):
            urls = self.urls()
        return calls, len(urls)

    def test_all_parts_are_counted_in_one_call_per_limit(self):
        calls, parts = self.hits()
        self.assertEqual(
            sorted(calls),
            sorted(
                [("user_burst", 1), ("user_sustained", 1)]  # the bootstrap request itself
                + [("user_burst", parts), ("user_sustained", parts)]
            ),
        )

    def test_each_part_still_spends_one_of_each_limit(self):
        parts = len(self.urls())
        self.assertEqual(self.spent(UserBurstThrottle), 1 + parts)
        self.assertEqual(self.spent(UserSustainedThrottle), 1 + parts)

    def test_the_parts_past_a_limit_are_left_out_and_recorded(self):
        everything = self.urls()
        cache.clear()
        with (
            mock.patch.object(UserBurstThrottle, "rate", "6/min"),
            self.assertLogs("origin.services.throttles", "WARNING") as logs,
        ):
            urls = self.urls()
        # One of the 6 went to the bootstrap itself: the first 5 parts fit, as one by one.
        self.assertEqual(urls, everything[:5])
        denied = [line for line in logs.output if "throttle.denied scope=user_burst" in line]
        self.assertEqual(len(denied), len(everything) - 5)

    def test_with_the_cache_down_every_part_is_still_answered(self):
        everything = self.urls()

        def down(throttle, key, cost):
            raise ConnectionInterrupted(connection=None)

        with mock.patch.object(WindowRateThrottle, "_hit", down):
            self.assertEqual(self.urls(), everything)

    def test_a_failure_while_counting_ahead_leaves_each_part_to_count_itself(self):
        with mock.patch(
            "origin.views.common.bootstrap_views.count_ahead", side_effect=RuntimeError
        ):
            parts = len(self.urls())
        self.assertEqual(self.spent(UserBurstThrottle), 1 + parts)


class BootstrapQueryCountTests(_BootstrapCase):
    def add_items(self, start, count):
        me, team = self.a_owner, self.team_a
        category = ToDoCategory.objects.create(team=team, user=me, name=f"c{start}")
        for i in range(start, start + count):
            group = ToDoGroup.objects.create(
                team=team, user=me, local_date=datetime.date.today() - datetime.timedelta(days=i)
            )
            item = ToDoItem.objects.create(group=group, category=category, title=f"t{i}")
            ToDoItemReminder.objects.create(item=item, remind_at=timezone.now())
            channel = Channel.objects.create(team=team, kind=ChannelKind.GM, title=f"ch{i}")
            ChannelMember.objects.create(channel=channel, user=me)
            message = Message.objects.create(
                channel=channel, sender=me, seq=1, body=[], body_text="hello"
            )
            Pin.objects.create(user=me, channel=channel)
            Flag.objects.create(user=me, message=message)
            MessageReminder.objects.create(user=me, message=message, remind_at=timezone.now())
            mention = MentionGroupMaster.objects.create(
                team=team, group_name=f"g{i}", created_by=me
            )
            MentionGroupMembers.objects.create(team=team, group=mention, user=me, added_by=me)
            milestone = MilestoneMaster.objects.create(
                team=team, project=self.project, reporter=me, title=f"m{i}"
            )
            MilestoneFavorite.objects.create(team=team, user=me, milestone=milestone)

    def queries(self):
        self.urls()  # first-read writes (the sprint config) and one-off lookups
        cache.clear()
        with CaptureQueriesContext(connection) as ctx:
            self.urls()
        return len(ctx.captured_queries)

    def test_the_number_of_queries_does_not_grow_with_the_items(self):
        self.add_items(0, 2)
        few = self.queries()
        self.add_items(2, 8)
        self.assertEqual(self.queries(), few)
