"""Reading that stays inside the plan limits (MIP-2636).

The per-minute read thresholds (300 calls, 3 MB) sat above the plan limits (Core: 60 a minute,
3,000 a day), so a stolen key reading at its limit raised nothing. Pins: the thresholds derived
from the plan are under its limits; 59 calls a minute for an hour on Core is one incident; hour and
day windows catch a slower reader and do not reset at midnight; the daily limit and repeated
per-minute refusals alert; none of it pauses anything; a new address is logged, not alerted. By default (`shadow`) only the
operator is told; `member` also writes the member's security log. The older 300-a-minute alert is
unchanged.
"""

from __future__ import annotations

import os
import uuid
from io import StringIO
from unittest import mock

from django.conf import settings
from django.core.cache import cache, caches
from django.core.management import call_command
from django.test import RequestFactory, SimpleTestCase, override_settings

from origin.models.common.api_key_models import SCOPE_READ, ApiKey
from origin.models.common.ops_models import OpsAlert
from origin.models.common.security_event_models import SecurityAction, SecurityEvent
from origin.services import credential_guard, mcp_tier_limits, throttles
from origin.tests.test_mcp_endpoint import McpBase

READ = SecurityAction.ALERT_READ_VOLUME
# Thu 2023-11-14 22:13:20 UTC, moved to the start of a minute.
START = 1_700_000_040.0


def _alerts(window=None, reason=None):
    """The member's security-log rows."""
    rows = SecurityEvent.objects.filter(action=READ)
    return [
        e
        for e in rows
        if (window is None or e.metadata.get("window") == window)
        and (reason is None or e.metadata.get("reason") == reason)
    ]


def _counted(check):
    """How many alerts of one check the operator's incidents hold, over every day and plan."""
    return sum(
        count
        for incident in _incidents()
        for row in incident.detail.get("counts", {}).values()
        for name, count in row.items()
        if name.split(":")[0] == check
    )


def _incidents():
    return OpsAlert.objects.filter(key__startswith="security:alert.read_volume")


class SustainedBase(McpBase):
    def setUp(self):
        super().setUp()
        cache.clear()
        self.addCleanup(cache.clear)
        self.addCleanup(setattr, throttles, "_down_until", 0.0)
        self.now = START
        patch = mock.patch.object(credential_guard.time, "time", side_effect=lambda: self.now)
        patch.start()
        self.addCleanup(patch.stop)
        self._plan("core")
        self._key(scope=SCOPE_READ)
        self.key = ApiKey.objects.get(user=self.user)

    def _plan(self, tier):
        patch = mock.patch(
            "origin.services.mcp_tier_limits.plan_for",
            side_effect=lambda uid, mode=None: mcp_tier_limits.Plan(tier, mode or "off"),
        )
        patch.start()
        self.addCleanup(patch.stop)

    def reads(self, count, *, chars=2_000, over=60.0):
        """`count` successful reads of the key, spread evenly over `over` seconds."""
        request = RequestFactory().post("/api/public/v1/mcp")
        request.auth = self.key
        request.user = self.user
        for i in range(count):
            self.now += over / count
            credential_guard.note_read(request, self.key, chars)


class ThresholdsAreUnderThePlanTests(SustainedBase):
    def test_every_plan_with_a_limit_has_thresholds_below_it(self):
        table = mcp_tier_limits.MCP_TIER_LIMITS_PROPOSED
        for tier in ("core", "pro", "max"):
            per_minute = table[tier][mcp_tier_limits.PER_MINUTE]
            per_day = table[tier][mcp_tier_limits.PER_DAY]
            plan = (tier, per_minute, per_day)
            minute, _ = credential_guard.sustained_limits("minute", plan, person=False)
            hour, _ = credential_guard.sustained_limits("hour", plan, person=False)
            day, _ = credential_guard.sustained_limits("day", plan, person=False)
            self.assertTrue(0 < minute < per_minute, tier)
            self.assertTrue(0 < hour < per_day, tier)
            self.assertTrue(0 < day < per_day, tier)

    def test_the_persons_day_stays_under_the_daily_limit_which_is_already_theirs(self):
        calls, _ = credential_guard.sustained_limits("day", ("core", 60, 3_000), person=True)
        self.assertLess(calls, 3_000)

    def test_the_live_plan_numbers_are_the_ones_used(self):
        row = settings.SEARCH_ENGINE["TIER_QUOTAS"]["core"]
        self.assertEqual(
            credential_guard.plan_numbers(self.user.id),
            ("core", row["mcp_calls_per_min"], row["mcp_calls_per_day"]),
        )

    def test_a_plan_with_no_limit_is_still_judged(self):
        for tier in ("free", "enterprise"):
            self._plan(tier)
            _tier, per_minute, per_day = credential_guard.plan_numbers(self.user.id)
            self.assertGreater(per_minute, 0)
            self.assertGreater(per_day, 0)

    @override_settings(SECURITY_READ_CALLS_PER_HOUR=0, SECURITY_READ_PLAN_PERCENT_HOUR=0)
    def test_zero_turns_a_call_threshold_off(self):
        calls, chars = credential_guard.sustained_limits("hour", ("core", 60, 3_000), person=False)
        self.assertEqual(calls, 0)
        self.assertGreater(chars, 0)


class ReadingAtTheLimitTests(SustainedBase):
    def test_59_calls_a_minute_for_an_hour_on_core_is_one_incident(self):
        for _ in range(60):
            self.reads(59)
        self.assertEqual(_incidents().count(), 1, "one message to the operator")
        # One count per window it passed: the minute at once, then the hour and the day.
        self.assertEqual([_counted(w) for w in ("minute", "hour", "day")], [1, 1, 1])
        incident = _incidents().get()
        self.assertIn("Unusual read volume", incident.summary)
        self.assertIn(f"key:{self.key.id}", incident.summary)
        self.assertEqual(_alerts(), [], "nothing in the member's security log")

    def test_a_reader_below_the_minute_number_is_caught_by_the_hour(self):
        for _ in range(26):  # 30 a minute: under 45 a minute, over 750 in an hour
            self.reads(30)
        self.assertEqual(_counted("minute"), 0)
        self.assertEqual(_counted("hour"), 1)
        self.assertIn("750 calls in the last hour", _incidents().get().summary)

    def test_the_day_window_does_not_reset_when_the_plan_limit_does(self):
        # 1,000 calls before 00:00 UTC and 1,000 after: neither side is over 1,800 alone.
        midnight = (int(START // 86400) + 1) * 86400
        self.now = midnight - 3600
        self.reads(1_000, over=3500)
        self.assertEqual(_counted("day"), 0)
        self.now = midnight
        self.reads(1_000, over=3500)
        self.assertEqual(_counted("day"), 1)

    def test_a_large_volume_in_an_hour_alerts_with_few_calls(self):
        with override_settings(SECURITY_READ_CHARS_PER_HOUR=1_000_000):
            self.reads(30, chars=40_000, over=3000)
        self.assertEqual(_counted("hour"), 1)

    def test_ordinary_use_raises_nothing(self):
        for _ in range(10):
            self.reads(20)
        self.assertEqual(_incidents().count(), 0)

    @override_settings(SECURITY_READ_PLAN_ALERTS="member")
    def test_member_mode_also_writes_the_members_log(self):
        for _ in range(60):
            self.reads(59)
        self.assertEqual(sorted(e.metadata["window"] for e in _alerts()), ["day", "hour", "minute"])
        for event in _alerts():
            self.assertFalse(event.metadata["would_suspend"])
        self.assertEqual(_incidents().count(), 1)
        self.assertEqual(_counted("hour"), 1)

    def test_an_unknown_mode_is_shadow(self):
        for value in ("", "members", "off"):
            with override_settings(SECURITY_READ_PLAN_ALERTS=value):
                self.assertEqual(credential_guard.plan_alerts_mode(), "shadow")

    def test_the_old_threshold_still_writes_the_members_log_as_its_own_incident(self):
        self.reads(320)
        old = _alerts()
        self.assertEqual(len(old), 1)
        self.assertEqual(old[0].metadata["calls_limit"], 300)
        self.assertNotIn("window", old[0].metadata)
        # The plan alert at 45 came first; the old one is not folded into it, so it is mailed.
        self.assertEqual(
            sorted(i.key for i in _incidents()),
            [
                f"security:alert.read_volume.plan:key:{self.key.id}",
                f"security:alert.read_volume:key:{self.key.id}",
            ],
        )

    def test_the_counts_command_prints_counts_only(self):
        for _ in range(60):
            self.reads(59)
        out = StringIO()
        call_command("read_alert_counts", stdout=out)
        text = out.getvalue()
        self.assertIn("mode: shadow", text)
        for check in ("minute", "hour", "day"):
            self.assertRegex(text, rf"{check} +core +1 +1\b")
        self.assertIn("callers: 1", text)
        for private in (str(self.key.id), str(self.user.id), self.user.email):
            self.assertNotIn(private, text)

    @override_settings(CREDENTIAL_AUTOSUSPEND_MODE="enforce")
    def test_it_never_pauses_the_key_even_in_enforce(self):
        for _ in range(60):
            self.reads(59)
        self.key.refresh_from_db()
        self.assertIsNone(self.key.suspended_at)
        self.assertFalse(
            SecurityEvent.objects.filter(action=SecurityAction.CREDENTIAL_SUSPENDED).exists()
        )


@override_settings(SECURITY_READ_REFUSALS_PER_HOUR=3)
class LimitRefusalTests(SustainedBase):
    """The real 429s, from the real limit gate."""

    def _limits(self, per_minute, per_day):
        table = {**settings.SEARCH_ENGINE["TIER_QUOTAS"]}
        table["core"] = {
            **table["core"],
            "mcp_calls_per_min": per_minute,
            "mcp_calls_per_day": per_day,
        }
        patched = override_settings(SEARCH_ENGINE={**settings.SEARCH_ENGINE, "TIER_QUOTAS": table})
        patched.enable()
        self.addCleanup(patched.disable)
        env = mock.patch.dict(os.environ, {mcp_tier_limits.MODE_ENV: "enforce"})
        env.start()
        self.addCleanup(env.stop)

    def call(self):
        return self._rpc("tools/call", {"name": "list_projects", "arguments": {}})

    def test_hitting_the_daily_limit_alerts_once(self):
        self._limits(per_minute=1_000, per_day=2)
        statuses = [self.call().status_code for _ in range(6)]
        self.assertEqual(statuses, [200, 200, 429, 429, 429, 429])
        self.assertEqual(_counted("daily_limit"), 1)
        incident = _incidents().get()
        self.assertIn("daily plan limit", incident.summary)
        self.assertEqual(incident.detail["caller"], f"key:{self.key.id}")
        self.assertEqual(_alerts(), [])

    def test_being_refused_many_times_by_the_minute_limit_alerts(self):
        self._limits(per_minute=1, per_day=10_000)
        for _ in range(3):
            self.call()
        self.assertEqual(_counted("minute_limit"), 0, "two refusals are not many")
        for _ in range(4):
            self.call()
        self.assertEqual(_counted("minute_limit"), 1)
        self.assertIn("refused 3 times", _incidents().get().summary)
        self.assertEqual(_counted("daily_limit"), 0)
        self.assertEqual(_alerts(), [])

    @override_settings(SECURITY_READ_PLAN_ALERTS="member")
    def test_member_mode_writes_the_limit_alert_to_the_members_log(self):
        self._limits(per_minute=1_000, per_day=2)
        for _ in range(4):
            self.call()
        self.assertEqual(len(_alerts(reason="daily_limit")), 1)

    def test_the_rest_throttle_counts_too(self):
        from origin.views.public.permissions import PublicApiThrottle

        with mock.patch.object(PublicApiThrottle, "rate", "1/min", create=True):
            self.client.credentials(HTTP_AUTHORIZATION=f"ApiKey {self.raw_key()}")
            statuses = [self.client.get("/api/public/v1/me/").status_code for _ in range(5)]
        self.assertEqual(statuses[0], 200)
        self.assertEqual(statuses[1:], [429] * 4)
        self.assertEqual(_counted("minute_limit"), 1)

    def raw_key(self):
        from origin.models.common.api_key_models import generate_key, hash_key

        raw = generate_key()
        ApiKey.objects.create(user=self.user, name="rest", key_hash=hash_key(raw), prefix=raw[:11])
        return raw


class RedisPipelineTests(SimpleTestCase):
    """The hour and day windows on a real Redis, where they are one pipeline. Skipped without one."""

    CACHES = {
        "default": {"BACKEND": "django.core.cache.backends.locmem.LocMemCache"},
        "throttle": {
            "BACKEND": "django_redis.cache.RedisCache",
            "LOCATION": os.environ.get("REDIS_URL") or "redis://redis:6379/15",
            "OPTIONS": {"SOCKET_CONNECT_TIMEOUT": 0.5, "SOCKET_TIMEOUT": 0.5},
            "KEY_PREFIX": "test_secread",
        },
    }

    def test_it_counts_slides_expires_and_reads_without_adding(self):
        with override_settings(CACHES=self.CACHES):
            redis = caches["throttle"]
            try:
                redis.client.get_client().ping()
            except Exception:  # noqa: BLE001 - no Redis here
                self.skipTest("no Redis")
            pair = (f"key:{uuid.uuid4()}", "hour")
            record = credential_guard.record_windows
            start = (int(START // 3600) + 1) * 3600
            with mock.patch.object(redis, "incr") as incr:
                self.assertEqual(record([pair], 1, 500, now=start)[pair], (1, 500))
                self.assertEqual(record([pair], 1, 500, now=start + 1)[pair], (2, 1000))
                # Half way through the next hour, half of the last one still counts.
                self.assertEqual(record([pair], 1, 0, now=start + 5400)[pair], (2, 500))
            incr.assert_not_called()
            key = credential_guard._long_key(pair[0], "hour", "calls", start // 3600)
            self.assertEqual(redis.get(key), 2)
            self.assertTrue(0 < redis.ttl(key) <= 7260)
            redis.delete_pattern(f"*{pair[0]}*")


class NewAddressShadowTests(SustainedBase):
    LOG = "origin.services.security_events"

    def use_from(self, address):
        cache.clear()  # the once-an-hour guard of `api_key.used`
        self.client.defaults["REMOTE_ADDR"] = address
        return self._rpc("tools/list")

    def lines(self, address):
        with self.assertLogs(self.LOG, level="INFO") as logs:
            self.use_from(address)
        return [m for m in logs.output if "security.shadow new_address" in m]

    def test_only_a_new_address_of_a_used_key_is_logged_without_the_address(self):
        self.assertEqual(self.lines("203.0.113.1"), [], "the first use ever")
        self.assertEqual(self.lines("203.0.113.1"), [], "the same address")
        new = self.lines("198.51.100.2")
        self.assertEqual(len(new), 1)
        self.assertIn(f"key:{self.key.id}", new[0])
        self.assertNotIn("198.51.100.2", new[0])
        self.assertEqual(_alerts(), [])

    @override_settings(SECURITY_NEW_ADDRESS_SHADOW=False)
    def test_it_can_be_turned_off(self):
        self.use_from("203.0.113.1")
        self.assertEqual(self.lines("198.51.100.2"), [])
