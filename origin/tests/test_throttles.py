"""Rate limits on authenticated endpoints, and how they fail (MIP-724).

Rates are patched down per test; the cache is the suite's shared
LocMemCache, cleared around each test so one test's counts can't 429
another. Most tests simulate a dead Redis with a stub that raises
`ConnectionInterrupted`; `TestARealUnreachableRedis` uses the real
django-redis backend, because what it raises is not what the stub does.
"""

from __future__ import annotations

import io
import time
from types import SimpleNamespace
from unittest import mock

from django.contrib.auth.models import AnonymousUser
from django.core.cache import cache
from django.core.management import call_command
from django.test import SimpleTestCase
from django_redis.cache import RedisCache
from django_redis.exceptions import ConnectionInterrupted
from rest_framework.settings import api_settings
from rest_framework.test import APIRequestFactory

from origin.search_engine.agent_views import (
    AgentAskView,
    AgentDecideView,
    AgentStepUndoView,
    NoteSummaryView,
    ThreadSummaryView,
)
from origin.search_engine.views import SearchView
from origin.services import throttles
from origin.services.throttles import (
    AuthThrottle,
    InviteThrottle,
    SearchThrottle,
    UserBurstThrottle,
    UserSustainedThrottle,
    denied_count,
    parse_rate,
)
from origin.tests.test_base import BaseAPITestCase
from origin.views.common import auth_views
from origin.views.common.auth_views import SignInBurstThrottle
from origin.views.common.team_views import InvitePreviewThrottle, InviteTeamMembersView
from origin.views.common.user_views import AccountExportView
from origin.views.task.task_views import TaskDependencyBatchListView
from origin.views.utils.batch_limits import (
    MAX_GROUP_MEMBERS_PER_ADD,
    MAX_INVITE_EMAILS,
    MAX_MENTIONS_PER_COMMENT,
)

_ME = "/api/v2/user/me/"
_SIGNIN = "/api/v2/user/signin/"
_RESET = "/api/v2/user/password-reset/request/"
_INVITE = "/api/v2/team/invite/"


class _Dead:
    """A throttle cache whose every call fails like an unreachable Redis."""

    def __getattr__(self, name):
        def fail(*args, **kwargs):
            raise ConnectionInterrupted(connection=None)

        return fail


class _ThrottleCase(BaseAPITestCase):
    def setUp(self):
        super().setUp()
        cache.clear()
        self.addCleanup(cache.clear)
        # The limits are fixed-window (`int(now // duration)`), so a test
        # that sends N requests under a `3/min` rate and expects the last
        # to be refused fails whenever the real clock crosses a minute (or
        # hour) boundary between them (MIP-858). Freeze the clock the
        # limiter reads at mid-minute and mid-hour. The fake goes on the
        # `throttles` module only: patching `time.time` itself would
        # freeze the stdlib for everyone, cache expiry included. It is
        # derived from the real clock so the hour bucket other code reads
        # (the `throttle_denials` command) still lines up.
        self.now = time.time() // 3600 * 3600 + 1830
        fake = SimpleNamespace(time=lambda: self.now, monotonic=time.monotonic)
        patcher = mock.patch.object(throttles, "time", fake)
        patcher.start()
        self.addCleanup(patcher.stop)
        # The breaker is per process; a test that trips it must not
        # leave the next one skipping the cache.
        self.addCleanup(setattr, throttles, "_down_until", 0.0)

    def dead_cache(self):
        return mock.patch.object(throttles, "caches", _DeadCaches())


class _DeadCaches:
    """Stands in for `django.core.cache.caches`; counts how often it was
    asked for a cache, so a test can see the breaker stop the asking."""

    def __init__(self):
        self.asked = 0

    def __getitem__(self, alias):
        self.asked += 1
        return _Dead()


class TestDefaultPerUserThrottle(_ThrottleCase):
    def test_every_authenticated_view_gets_it_by_default(self):
        self.assertEqual(
            list(api_settings.DEFAULT_THROTTLE_CLASSES),
            [UserBurstThrottle, UserSustainedThrottle],
        )

    def test_a_user_past_the_burst_rate_gets_429_with_retry_after(self):
        self.authenticate()
        with mock.patch.object(UserBurstThrottle, "rate", "3/min"):
            codes = [self.client.get(_ME).status_code for _ in range(4)]
        self.assertEqual(codes[:3], [200, 200, 200])
        self.assertEqual(codes[3], 429)
        with mock.patch.object(UserBurstThrottle, "rate", "3/min"):
            r = self.client.get(_ME)
        self.assertEqual(r.status_code, 429)
        self.assertGreater(int(r["Retry-After"]), 0)
        self.assertLessEqual(int(r["Retry-After"]), 60)

    def test_the_window_is_fixed_so_a_new_minute_starts_a_new_count(self):
        # The documented trade-off of the fixed window: the budget resets
        # at the boundary, so a burst split across it is not refused. This
        # is exactly what the other tests in this file must never straddle.
        self.authenticate()
        self.now = self.now // 60 * 60 + 59
        with mock.patch.object(UserBurstThrottle, "rate", "3/min"):
            before = [self.client.get(_ME).status_code for _ in range(3)]
            self.now += 2
            after = self.client.get(_ME).status_code
            again = [self.client.get(_ME).status_code for _ in range(3)]
        self.assertEqual(before, [200, 200, 200])
        self.assertEqual(after, 200)
        # The new window holds its own budget of 3, one already spent.
        self.assertEqual(again, [200, 200, 429])

    def test_a_request_in_an_open_window_costs_one_cache_round_trip(self):
        # MIP-2727: every request passes two of these, so the old add-then-incr pair was four Redis
        # trips on every request. Only the first request of a window needs the add.
        calls = []
        real = cache

        class _Recorder:
            def __getattr__(self, name):
                fn = getattr(real, name)

                def wrapped(*args, **kwargs):
                    calls.append(name)
                    return fn(*args, **kwargs)

                return wrapped

        throttle = UserBurstThrottle()
        with mock.patch.object(throttles, "throttle_cache", lambda **kw: _Recorder()):
            first = throttle._hit("throttle:test:window", 1)
            second = throttle._hit("throttle:test:window", 1)
            third = throttle._hit("throttle:test:window", 2)
        self.assertEqual((first, second, third), (1, 2, 4))
        self.assertEqual(calls, ["incr", "add", "incr", "incr"])

    def test_two_first_requests_of_a_window_both_count(self):
        # Both saw no key; one add wins, the other falls back to an incr: nobody's request is lost.
        class _Racing:
            def __init__(self):
                self.value = None

            def incr(self, key, cost):
                if self.value is None:
                    raise ValueError(key)
                self.value += cost
                return self.value

            def add(self, key, cost, timeout):
                if self.value is None:
                    self.value = cost
                    return True
                return False

        racing = _Racing()
        throttle = UserBurstThrottle()
        with mock.patch.object(throttles, "throttle_cache", lambda **kw: racing):
            with mock.patch.object(racing, "incr", wraps=racing.incr) as incr:
                # Request A and B both get "no such key" from their first incr, before A's add lands.
                incr.side_effect = [ValueError("k"), ValueError("k"), 2]
                a = throttle._hit("k", 1)  # incr -> ValueError, add wins
                b = throttle._hit("k", 1)  # incr -> ValueError, add loses, incr -> 2
        self.assertEqual((a, b), (1, 2))

    def test_a_key_that_expires_between_the_add_and_the_incr_restarts_the_window(self):
        class _Expiring:
            sets = []

            def incr(self, key, cost):
                raise ValueError(key)

            def add(self, key, cost, timeout):
                return False

            def set(self, key, cost, timeout):
                self.sets.append((key, cost, timeout))

        gone = _Expiring()
        throttle = UserBurstThrottle()
        with mock.patch.object(throttles, "throttle_cache", lambda **kw: gone):
            self.assertEqual(throttle._hit("k", 3), 3)
        self.assertEqual(gone.sets, [("k", 3, throttle.duration + 1)])

    def test_the_budget_is_per_user(self):
        with mock.patch.object(UserBurstThrottle, "rate", "2/min"):
            self.authenticate(self.user)
            self.client.get(_ME)
            self.client.get(_ME)
            self.assertEqual(self.client.get(_ME).status_code, 429)
            self.authenticate(self.user2)
            self.assertEqual(self.client.get(_ME).status_code, 200)

    def test_the_sustained_limit_applies_too(self):
        self.authenticate()
        with mock.patch.object(UserSustainedThrottle, "rate", "2/hour"):
            codes = [self.client.get(_ME).status_code for _ in range(3)]
        self.assertEqual(codes, [200, 200, 429])

    def test_anonymous_requests_are_left_to_the_per_ip_throttles(self):
        with mock.patch.object(UserBurstThrottle, "rate", "1/min"):
            codes = [self.client.get("/api/v2/health/").status_code for _ in range(3)]
        self.assertNotIn(429, codes)

    def test_a_dead_cache_lets_requests_through(self):
        self.authenticate()
        with self.dead_cache(), self.assertLogs("origin.services.throttles", "WARNING") as logs:
            r = self.client.get(_ME)
        self.assertEqual(r.status_code, 200)
        self.assertTrue(any("action=allow" in line for line in logs.output))

    def test_a_dead_cache_trips_the_breaker_so_later_requests_skip_it(self):
        self.authenticate()
        dead = _DeadCaches()
        with (
            mock.patch.object(throttles, "caches", dead),
            self.assertLogs("origin.services.throttles", "WARNING"),
        ):
            self.client.get(_ME)
            tried_first = dead.asked
            self.client.get(_ME)
        self.assertGreater(tried_first, 0)
        self.assertEqual(dead.asked, tried_first)


class TestAuthThrottlesFailClosed(_ThrottleCase):
    def test_every_auth_throttle_is_fail_closed(self):
        classes = [
            auth_views.SignInBurstThrottle,
            auth_views.SignInSustainedThrottle,
            auth_views.SignUpThrottle,
            auth_views.PasswordResetRequestThrottle,
            auth_views.PasswordResetConfirmThrottle,
            auth_views.ResendVerificationThrottle,
            auth_views.DemoSignInThrottle,
        ]
        for cls in classes:
            with self.subTest(cls=cls.__name__):
                self.assertTrue(issubclass(cls, AuthThrottle))
                self.assertTrue(cls.fail_closed)

    def test_a_caller_with_a_session_counts_by_address_too(self):
        factory = APIRequestFactory()
        for cls in (AuthThrottle, *AuthThrottle.__subclasses__(), InvitePreviewThrottle):
            if cls.get_cache_key not in (
                AuthThrottle.get_cache_key,
                InvitePreviewThrottle.get_cache_key,
            ):
                continue  # it counts something else, such as the typed address
            if not (getattr(cls, "rate", None) and getattr(cls, "scope", None)):
                continue
            with self.subTest(cls=cls.__name__):
                request = factory.get("/", REMOTE_ADDR="192.0.2.1")
                request.user = AnonymousUser()
                anonymous = cls().get_cache_key(request, None)
                request.user = self.user
                self.assertEqual(cls().get_cache_key(request, None), anonymous)
                self.assertIn("192.0.2.1", anonymous)

    def test_sign_in_refuses_when_the_cache_is_down(self):
        body = {"email": "nobody@example.com", "password": "wrong-password"}
        with self.dead_cache(), self.assertLogs("origin.services.throttles", "ERROR") as logs:
            r = self.client.post(_SIGNIN, body, format="json")
        self.assertEqual(r.status_code, 429)
        self.assertEqual(r["Retry-After"], "60")
        self.assertTrue(any("action=refuse" in line for line in logs.output))

    def test_password_reset_refuses_when_the_cache_is_down(self):
        with self.dead_cache(), self.assertLogs("origin.services.throttles", "ERROR"):
            r = self.client.post(_RESET, {"email": "nobody@example.com"})
        self.assertEqual(r.status_code, 429)

    def test_the_breaker_does_not_hold_sign_in_shut(self):
        # Something else tripped the breaker; Redis is back. Sign-in
        # must go back to the cache, not stay refused for 5 s.
        throttles._trip_breaker()
        body = {"email": "nobody@example.com", "password": "wrong-password"}
        self.assertEqual(self.client.post(_SIGNIN, body, format="json").status_code, 401)

    def test_one_ipv6_network_is_one_caller(self):
        def statuses(addresses):
            cache.clear()
            body = {"email": "nobody@example.com", "password": "x"}
            return [
                self.client.post(_SIGNIN, body, format="json", REMOTE_ADDR=a).status_code
                for a in addresses
            ]

        with mock.patch.object(SignInBurstThrottle, "rate", "3/min"):
            same = statuses(f"2001:db8:1:2::{n}" for n in range(1, 5))
            apart = statuses(f"2001:db8:1:{n}::1" for n in range(1, 5))
            mapped = statuses(f"::ffff:192.0.2.{n}" for n in range(1, 5))
        self.assertEqual(same[-1], 429)
        self.assertNotIn(429, same[:-1] + apart + mapped)

    def test_a_count_a_view_makes_itself(self):
        over = [throttles.count_use("x", "a", "2/hour") for _ in range(4)]
        self.assertEqual(over, [-1, 0, 1, 2])
        self.assertEqual(throttles.count_use("x", "b", "2/hour"), -1)
        self.now += 3600
        self.assertEqual(throttles.count_use("x", "a", "2/hour"), -1)
        with self.dead_cache():
            self.assertGreater(throttles.count_use("x", "a", "2/hour"), 0)

    def test_sign_in_still_counts_when_the_cache_is_up(self):
        body = {"email": "nobody@example.com", "password": "wrong-password"}
        with mock.patch.object(SignInBurstThrottle, "rate", "1/min"):
            codes = [self.client.post(_SIGNIN, body, format="json").status_code for _ in range(2)]
        self.assertEqual(codes, [401, 429])


class TestARealUnreachableRedis(_ThrottleCase):
    """The real backend, as the `throttle` alias is configured, on a port nothing listens on."""

    def unreachable_redis(self):
        backend = RedisCache(
            "redis://127.0.0.1:1/0",
            {
                "OPTIONS": {
                    "CLIENT_CLASS": "django_redis.client.DefaultClient",
                    "SOCKET_CONNECT_TIMEOUT": 0.5,
                    "SOCKET_TIMEOUT": 0.5,
                    "IGNORE_EXCEPTIONS": False,
                }
            },
        )
        return mock.patch.object(throttles, "caches", {"throttle": backend, "default": backend})

    def test_a_signed_in_request_is_allowed(self):
        self.authenticate()
        with (
            self.unreachable_redis(),
            self.assertLogs("origin.services.throttles", "WARNING") as logs,
        ):
            r = self.client.get(_ME)
        self.assertEqual(r.status_code, 200)
        self.assertTrue(any("action=allow" in line for line in logs.output))

    def test_sign_in_is_refused(self):
        body = {"email": "nobody@example.com", "password": "wrong-password"}
        with self.unreachable_redis(), self.assertLogs("origin.services.throttles", "ERROR"):
            r = self.client.post(_SIGNIN, body, format="json")
        self.assertEqual(r.status_code, 429)


class TestDenialsAreLoggedAndCounted(_ThrottleCase):
    def test_a_429_logs_the_scope_user_and_path_and_bumps_the_count(self):
        self.authenticate()
        with (
            mock.patch.object(UserBurstThrottle, "rate", "1/min"),
            self.assertLogs("origin.services.throttles", "WARNING") as logs,
        ):
            self.client.get(_ME)
            self.client.get(_ME)
            self.client.get(_ME)
        denied = [line for line in logs.output if "throttle.denied" in line]
        self.assertEqual(len(denied), 2)
        self.assertIn("scope=user_burst", denied[0])
        self.assertIn(f"user={self.user.pk}", denied[0])
        self.assertIn(f"path={_ME}", denied[0])
        self.assertEqual(denied_count("user_burst"), 2)

    def test_an_auth_429_is_counted_by_ip(self):
        body = {"email": "nobody@example.com", "password": "wrong-password"}
        with (
            mock.patch.object(SignInBurstThrottle, "rate", "1/min"),
            self.assertLogs("origin.services.throttles", "WARNING") as logs,
        ):
            self.client.post(_SIGNIN, body, format="json")
            self.client.post(_SIGNIN, body, format="json")
        denied = [line for line in logs.output if "scope=signin_burst" in line]
        self.assertTrue(denied)
        # Never the address itself (MIP-1788): a keyed marker that still tells
        # one caller from another.
        self.assertNotRegex("\n".join(logs.output), r"\b\d{1,3}(?:\.\d{1,3}){3}\b")
        self.assertRegex(denied[0], r" client=[0-9a-f]{10} ")
        self.assertNotIn(" ip=", denied[0])
        self.assertEqual(denied_count("signin_burst"), 1)

    def test_the_marker_tells_callers_apart_and_is_stable(self):
        body = {"email": "nobody@example.com", "password": "wrong-password"}
        seen = {}
        for address in ("203.0.113.7", "203.0.113.8", "203.0.113.7"):
            cache.clear()
            with (
                mock.patch.object(SignInBurstThrottle, "rate", "1/min"),
                self.assertLogs("origin.services.throttles", "WARNING") as logs,
            ):
                self.client.post(_SIGNIN, body, format="json", REMOTE_ADDR=address)
                self.client.post(_SIGNIN, body, format="json", REMOTE_ADDR=address)
            line = next(x for x in logs.output if "throttle.denied" in x)
            seen.setdefault(address, set()).add(line.split(" client=")[1].split(" ")[0])
        self.assertEqual(len(seen["203.0.113.7"]), 1)
        self.assertNotEqual(seen["203.0.113.7"], seen["203.0.113.8"])

    def test_the_command_reports_the_counts(self):
        self.authenticate()
        with (
            mock.patch.object(UserBurstThrottle, "rate", "1/min"),
            self.assertLogs("origin.services.throttles", "WARNING"),
        ):
            self.client.get(_ME)
            self.client.get(_ME)
        out = io.StringIO()
        call_command("throttle_denials", stdout=out)
        self.assertIn("user_burst: 1", out.getvalue())

    def test_every_throttle_on_a_route_records_its_denials(self):
        # A stock DRF throttle 429s silently and reads the IGNORE_EXCEPTIONS
        # cache; one added later would be invisible to `throttle_denials`.
        from django.urls import get_resolver

        def views(patterns):
            for p in patterns:
                if hasattr(p, "url_patterns"):
                    yield from views(p.url_patterns)
                elif cls := getattr(p.callback, "cls", None):
                    yield cls

        seen = {t for v in views(get_resolver().url_patterns) for t in v.throttle_classes}
        self.assertIn(throttles.UserBurstThrottle, seen)
        for t in seen:
            with self.subTest(throttle=t.__name__):
                self.assertTrue(
                    issubclass(t, (throttles.WindowRateThrottle, throttles.RecordedThrottleMixin))
                )

    def test_the_command_says_so_when_nothing_was_refused(self):
        out = io.StringIO()
        call_command("throttle_denials", "--hours", "2", stdout=out)
        self.assertIn("No 429s", out.getvalue())


class TestScopedThrottles(_ThrottleCase):
    def test_expensive_views_carry_their_scope_and_keep_the_defaults(self):
        expected = {
            SearchView: "search",
            AgentAskView: "agent",
            AgentDecideView: "agent",
            AgentStepUndoView: "agent_undo",
            NoteSummaryView: "agent_summary",
            ThreadSummaryView: "agent_summary",
            AccountExportView: "export",
            InviteTeamMembersView: "invite",
            TaskDependencyBatchListView: "batch_read",
        }
        for view, scope in expected.items():
            with self.subTest(view=view.__name__):
                scopes = [t.scope for t in view.throttle_classes]
                self.assertIn(scope, scopes)
                self.assertIn(UserBurstThrottle, view.throttle_classes)
                self.assertIn(UserSustainedThrottle, view.throttle_classes)

    def test_every_window_scope_has_a_rate_in_settings(self):
        # A scope with no rate raises ImproperlyConfigured on the first
        # request to its view — in production, not at import.
        rates = api_settings.DEFAULT_THROTTLE_RATES
        for cls in _all_subclasses(throttles.WindowRateThrottle):
            # `public_api_daily` takes its rate from its own variable and is off without it.
            if cls.rate or cls.scope == "public_api_daily":
                continue
            with self.subTest(scope=cls.scope):
                self.assertIn(cls.scope, rates)
                parse_rate(rates[cls.scope])

    def test_search_is_throttled(self):
        self.authenticate()
        body = {"query": "x", "team_id": str(self.team.team_id)}
        with (
            mock.patch.object(SearchThrottle, "rate", "1/min"),
            mock.patch("origin.search_engine.views.search", return_value={"results": []}),
        ):
            self.client.post("/api/v2/search/", body, format="json")
            r = self.client.post("/api/v2/search/", body, format="json")
        self.assertEqual(r.status_code, 429)

    def test_export_is_throttled(self):
        self.authenticate()
        with mock.patch.object(throttles.ExportThrottle, "rate", "1/hour"):
            first = self.download_account()
            second = self.download_account()
        self.assertEqual(first.status_code, 200)
        self.assertEqual(second.status_code, 429)

    def test_agent_scope_counts_only_posts(self):
        # `methods` is the contract: a GET on an agent-scoped view must
        # not spend the ask budget; a POST must.
        get = mock.Mock(method="GET", user=self.user)
        post = mock.Mock(method="POST", user=self.user)
        with mock.patch.object(throttles.AgentThrottle, "rate", "1/min"):
            throttle = throttles.AgentThrottle()
            self.assertTrue(throttle.allow_request(get, None))
            self.assertTrue(throttle.allow_request(get, None))
            self.assertTrue(throttle.allow_request(post, None))
            with self.assertLogs("origin.services.throttles", "WARNING"):
                self.assertFalse(throttle.allow_request(post, None))


class TestInviteBudgetIsInAddresses(_ThrottleCase):
    def _invite(self, emails):
        return self.client.post(
            _INVITE, {"team_id": str(self.team.team_id), "emails": emails}, format="json"
        )

    def test_one_request_cannot_carry_more_than_the_cap(self):
        self.authenticate()
        emails = [f"p{i}@example.com" for i in range(MAX_INVITE_EMAILS + 1)]
        with mock.patch("origin.views.common.team_views.send_templated_email") as send:
            r = self._invite(emails)
        self.assertEqual(r.status_code, 400)
        self.assertEqual(r.json()["limit"], MAX_INVITE_EMAILS)
        send.assert_not_called()

    def test_the_cap_itself_is_allowed(self):
        self.authenticate()
        emails = [f"p{i}@example.com" for i in range(MAX_INVITE_EMAILS)]
        with mock.patch("origin.views.common.team_views.send_templated_email"):
            r = self._invite(emails)
        self.assertEqual(r.status_code, 200)

    def test_addresses_not_requests_spend_the_budget(self):
        self.authenticate()
        with (
            mock.patch.object(InviteThrottle, "rate", "5/hour"),
            mock.patch("origin.views.common.team_views.send_templated_email") as send,
        ):
            first = self._invite([f"a{i}@example.com" for i in range(4)])
            second = self._invite(["b0@example.com", "b1@example.com"])
        self.assertEqual(first.status_code, 200)
        self.assertEqual(second.status_code, 429)
        self.assertEqual(send.call_count, 4)

    def test_duplicates_in_one_request_cost_once(self):
        throttle = InviteThrottle()
        request = mock.Mock(data={"emails": ["A@x.com", "a@x.com ", "b@x.com", ""]})
        self.assertEqual(throttle.cost(request), 2)


class TestPerItemCaps(_ThrottleCase):
    def test_a_comment_cannot_mention_more_than_the_cap(self):
        from origin.models.project.prj_models import ProjectMaster, ProjectMembers
        from origin.models.task.task_models import TaskCommentMentionFact, TaskMaster

        project = ProjectMaster.objects.create(project_name="P", team=self.team, owner=self.user)
        ProjectMembers.objects.create(project=project, attendee=self.user)
        task = TaskMaster.objects.create(team=self.team, project=project, title="T")
        self.authenticate()
        ids = [str(self.user2.id)] * (MAX_MENTIONS_PER_COMMENT + 1)
        r = self.client.post(
            "/api/v2/task/comment/mention/",
            {
                "task_id": task.task_id,
                "team_id": str(self.team.team_id),
                "comment_id": 1,
                "mentioned_user_ids": ids,
            },
            format="json",
        )
        self.assertEqual(r.status_code, 400)
        # Refused before the per-id loop, not partway through it: the
        # loop would 400 too (duplicate ids), but only after writing rows.
        self.assertEqual(r.json().get("limit"), MAX_MENTIONS_PER_COMMENT)
        self.assertFalse(TaskCommentMentionFact.objects.filter(task=task).exists())

    def test_a_group_add_cannot_carry_more_than_the_cap(self):
        self.authenticate()
        ids = [str(self.user2.id)] * (MAX_GROUP_MEMBERS_PER_ADD + 1)
        r = self.client.post(
            "/api/v2/mention-group/members/",
            {"group_id": 1, "user_ids": ids},
            format="json",
        )
        self.assertEqual(r.status_code, 400)
        self.assertEqual(r.json().get("limit"), MAX_GROUP_MEMBERS_PER_ADD)


class TestRateParsing(SimpleTestCase):
    def test_spellings(self):
        self.assertEqual(parse_rate("600/min"), (600, 60))
        self.assertEqual(parse_rate("20000/hour"), (20000, 3600))
        self.assertEqual(parse_rate("5/h"), (5, 3600))
        self.assertEqual(parse_rate("2/day"), (2, 86400))
        self.assertEqual(parse_rate("1/s"), (1, 1))


class TestRatesComeFromSettings(SimpleTestCase):
    def test_env_names_feed_the_rates(self):
        # The rates are read from the environment at settings import; this
        # pins the scopes a deploy can tune, so renaming one is a diff.
        self.assertTrue(
            {
                "user_burst",
                "user_sustained",
                "search",
                "agent",
                "agent_summary",
                "agent_undo",
                "export",
                "invite",
                "batch_read",
            }
            <= set(api_settings.DEFAULT_THROTTLE_RATES)
        )


def _all_subclasses(cls):
    for sub in cls.__subclasses__():
        yield sub
        yield from _all_subclasses(sub)
