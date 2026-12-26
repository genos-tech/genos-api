"""Huddle rows as personal data, the call to LiveKit, the push to sockets, the settings (MIP-3530)."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from datetime import timedelta
from unittest import mock

import jwt
import requests
from django.core.exceptions import ImproperlyConfigured
from django.test import SimpleTestCase, override_settings
from django.utils import timezone

from apis.settings import _huddle_minutes_by_plan, _huddle_number, _validate_livekit
from origin.models.chat.huddle_models import Huddle, HuddleParticipant
from origin.models.common.team_models import TeamMaster, TeamMembers
from origin.models.common.user_models import TIER_CHOICES
from origin.services import livekit, realtime_push, retention, team_purge
from origin.services.account_deletion import delete_account
from origin.services.account_export import build_export
from origin.tests.huddle_support import (
    KEY,
    NOW,
    ON,
    SECRET,
    FreshLiveKitMixin,
    HuddleMixin,
    moment,
)
from origin.tests.test_base import BaseAPITestCase


class PersonalDataTests(HuddleMixin, BaseAPITestCase):
    def test_the_export_has_my_huddles_and_nobody_elses(self):
        mine = self.enter(self.user)
        self.enter(self.user2)
        self.leave(mine)
        self.join(self.user, self.make_chat(self.user, self.user2))  # never went in

        doc = build_export(self.user)

        self.assertEqual(
            doc["huddles"],
            [
                {
                    "huddle_id": str(mine.huddle_id),
                    "channel_id": str(self.chat.id),
                    "team_id": str(self.team.team_id),
                    "joined_at": moment(NOW).isoformat(),
                    "left_at": moment(NOW + 60).isoformat(),
                }
            ],
        )
        self.assertNotIn(str(self.user2.id), json.dumps(doc["huddles"]))
        self.assertEqual(doc["export_limits"]["huddles"]["truncated"], False)

    def test_deleting_the_account_removes_the_persons_rows_only(self):
        gone, stays = self.enter(self.user2), self.enter(self.user)
        self.leave(gone)

        delete_account(self.user2)

        self.assertEqual(list(HuddleParticipant.objects.values_list("pk", flat=True)), [stays.pk])
        # What the team used this month holds nothing about the person, and stays.
        self.assertEqual(Huddle.objects.get().participant_seconds, 60)

    def test_purging_a_closed_team_takes_its_huddles(self):
        owner = self.make_user("lonely")
        team = self.make_team(owner)
        self.enter(owner, self.make_chat(owner, self.user2, team=team))
        TeamMembers.objects.filter(team=team).update(is_deleted=True)
        TeamMaster.objects.filter(pk=team.pk).update(is_deleted=True)
        with mock.patch("origin.services.demo_seeder._purge_team_chunks", create=True):
            self.assertTrue(team_purge.purge_team(team.team_id).purged)
        self.assertEqual(Huddle.objects.count(), 0)
        self.assertEqual(HuddleParticipant.objects.count(), 0)


class RetentionTests(HuddleMixin, BaseAPITestCase):
    def setUp(self):
        super().setUp()
        self.policy = retention.BY_NAME["huddles"]
        self.row = self.enter(self.user)

    def _run(self, days):
        with mock.patch.dict("os.environ", {"RETENTION_HUDDLES_DAYS": str(days)}):
            return retention.run_policy(self.policy)

    def _ended(self, days, **fields):
        ended = timezone.now() - timedelta(days=days)
        Huddle.objects.update(**{"created_at": ended, "ended_at": ended, **fields})

    def test_the_approved_period_is_ninety_days_after_the_huddle_ended(self):
        self.assertEqual(self.policy.approved_days, 90)
        self._ended(89)
        self.assertEqual(self._run(self.policy.approved_days).changed, 0)
        self._ended(91)
        self.assertEqual(self._run(self.policy.approved_days).changed, 1)

    def test_without_the_variable_everything_is_kept(self):
        """The approved period is never a default: only `RETENTION_HUDDLES_DAYS` deletes."""
        self._ended(5000)
        with mock.patch.dict("os.environ"):
            __import__("os").environ.pop("RETENTION_HUDDLES_DAYS", None)
            self.assertTrue(retention.run_policy(self.policy).skipped)
        self.assertEqual(Huddle.objects.count(), 1)

    def test_a_period_removes_old_ended_huddles_with_their_people(self):
        self._ended(100)
        self.assertEqual(self._run(90).changed, 1)
        self.assertEqual(HuddleParticipant.objects.count(), 0)

    def test_a_huddle_that_has_not_ended_is_never_taken(self):
        Huddle.objects.update(created_at=timezone.now() - timedelta(days=900))
        self.assertEqual(self._run(90).changed, 0)

    def test_this_months_huddles_go_too(self):
        """The month's minutes are counted in `HuddleUsage` (`test_huddle_minutes`)."""
        self._ended(3, created_at=timezone.now())
        self.assertEqual(self._run(1).changed, 1)


@override_settings(**ON)
class CreateRoomTests(FreshLiveKitMixin, SimpleTestCase):
    """The one HTTP call to LiveKit."""

    def _answer(self, status=200, body='{"sid": "RM_x", "name": "huddle-1"}'):
        answer = requests.Response()
        answer.status_code = status
        answer._content = body.encode()
        return answer

    def test_what_is_sent(self):
        with mock.patch.object(livekit.requests, "post", return_value=self._answer()) as post:
            self.assertEqual(livekit.create_room("huddle-1"), "RM_x")

        url = post.call_args.args[0]
        sent = post.call_args.kwargs
        self.assertEqual(url, "https://livekit.example.test/twirp/livekit.RoomService/CreateRoom")
        self.assertEqual(
            sent["json"],
            {
                "name": "huddle-1",
                "empty_timeout": 600,
                "departure_timeout": 30,
                "max_participants": 25,
            },
        )
        self.assertEqual(sent["timeout"], (2, 3))
        self.assertFalse(sent["allow_redirects"])
        claims = jwt.decode(
            sent["headers"]["Authorization"].removeprefix("Bearer "),
            SECRET,
            algorithms=["HS256"],
            issuer=KEY,
        )
        self.assertEqual(claims["video"], {"roomCreate": True})
        self.assertLessEqual(claims["exp"] - claims["iat"], 60)

    @override_settings(LIVEKIT_URL="ws://livekit:7880/")
    def test_our_own_server_works_by_its_address_alone(self):
        with mock.patch.object(livekit.requests, "post", return_value=self._answer()) as post:
            livekit.create_room("huddle-1")
        self.assertEqual(
            post.call_args.args[0], "http://livekit:7880/twirp/livekit.RoomService/CreateRoom"
        )

    def test_every_kind_of_failure_is_one_error_that_says_nothing_secret(self):
        failures = [
            {"side_effect": requests.exceptions.ReadTimeout("no answer")},
            {"side_effect": requests.exceptions.ConnectionError("refused")},
            {"return_value": self._answer(500, "oops")},
            {"return_value": self._answer(401, '{"code":"unauthenticated"}')},
            {"return_value": self._answer(302, "")},
            {"return_value": self._answer(200, "<html>")},
            {"return_value": self._answer(200, "[]")},
            {"return_value": self._answer(200, "{}")},
        ]
        for failure in failures:
            with (
                self.subTest(failure=str(failure)),
                mock.patch.object(livekit.requests, "post", **failure),
                self.assertLogs("origin.services.livekit", level="WARNING") as logs,
                mock.patch.object(livekit, "_quiet_until", 0.0),
                self.assertRaises(livekit.LiveKitUnavailable),
            ):
                livekit.create_room("huddle-1")
            self.assertNotIn(SECRET, "\n".join(logs.output))
            self.assertNotIn("eyJ", "\n".join(logs.output))


@override_settings(**ON)
class QuietTests(FreshLiveKitMixin, SimpleTestCase):
    """After LiveKit gave no answer, people who join are told at once for a few seconds."""

    def setUp(self):
        super().setUp()
        self.clock = 1000.0
        for target, name, new in (
            (livekit.time, "monotonic", lambda: self.clock),
            (livekit.requests, "post", mock.DEFAULT),
        ):
            patcher = mock.patch.object(target, name, new)
            started = patcher.start()
            self.addCleanup(patcher.stop)
        self.post = started
        self.post.side_effect = requests.exceptions.ReadTimeout

    def works(self):
        answer = requests.Response()
        answer.status_code, answer._content = 200, b'{"sid": "RM_x"}'
        self.post.side_effect, self.post.return_value = None, answer

    def refused(self):
        with self.assertRaises(livekit.LiveKitUnavailable):
            livekit.create_room("huddle-1")

    def test_only_the_first_one_waits(self):
        for _ in range(5):
            self.refused()
        self.assertEqual(self.post.call_count, 1)

    def test_after_the_pause_one_asks_and_the_others_are_told_at_once(self):
        self.refused()
        self.clock += livekit.QUIET_SECONDS

        def others_meanwhile(*args, **kwargs):
            self.post.side_effect = requests.exceptions.ReadTimeout
            self.refused()
            raise requests.exceptions.ReadTimeout

        self.post.side_effect = others_meanwhile
        self.refused()
        self.assertEqual(self.post.call_count, 2)

    def test_an_answer_ends_the_pause(self):
        self.refused()
        self.clock += livekit.QUIET_SECONDS
        self.works()
        for _ in range(3):
            self.assertEqual(livekit.create_room("huddle-1"), "RM_x")

    def test_a_quick_refusal_starts_no_pause(self):
        self.works()
        self.post.return_value.status_code = 500
        for _ in range(2):
            self.refused()
        self.assertEqual(self.post.call_count, 2)

    def test_removing_people_and_the_check_do_not_pause(self):
        self.refused()
        for call in (
            lambda: livekit.remove_participant("huddle-1", "who"),
            lambda: livekit.delete_room("huddle-1"),
            livekit.list_rooms,
        ):
            with self.assertRaises(livekit.LiveKitUnavailable):
                call()
        self.assertEqual(self.post.call_count, 4)


@override_settings(SOCKETS_INTERNAL_URL="http://sockets.test", SOCKETS_INTERNAL_SECRET="s" * 40)
class PushTests(BaseAPITestCase):
    PEOPLE = [{"id": "p-1", "userId": "u-1"}]

    def setUp(self):
        super().setUp()
        from origin.models.chat.unified_models import Channel, ChannelKind

        self.chat = Channel.objects.create(team=self.team, kind=ChannelKind.GM, title="secret")
        self.huddle = Huddle.objects.create(channel=self.chat, team=self.team)
        patcher = mock.patch.object(realtime_push, "_post", return_value=True)
        self.post = patcher.start()
        self.addCleanup(patcher.stop)

    def push(self, event="huddle.updated", people=None):
        with self.captureOnCommitCallbacks(execute=True):
            realtime_push.push_huddle(event, self.huddle, self.PEOPLE if people is None else people)

    def test_the_payload_is_the_one_genos_sockets_defines(self):
        """`build_huddle_push` in genos-sockets refuses any other shape (MIP-3529)."""
        self.push()
        payload, path = self.post.call_args.args[:2]
        self.assertEqual(path, "/internal/broadcast/huddle")
        self.assertEqual(
            payload,
            {
                "event": "huddle.updated",
                "huddleId": str(self.huddle.pk),
                "channelId": str(self.chat.id),
                "channelKind": 2,
                "participants": self.PEOPLE,
            },
        )

    def test_nothing_is_sent_when_the_change_is_rolled_back(self):
        with self.captureOnCommitCallbacks(execute=False) as callbacks:
            realtime_push.push_huddle("huddle.updated", self.huddle, self.PEOPLE)
        self.post.assert_not_called()
        self.assertEqual(len(callbacks), 1)

    def test_not_configured_or_broken_is_quiet(self):
        with override_settings(SOCKETS_INTERNAL_URL=""):
            self.push()
        self.post.assert_not_called()
        with override_settings(SOCKETS_INTERNAL_SECRET=""):
            self.push()
        self.post.assert_not_called()
        self.post.side_effect = RuntimeError("boom")
        with self.assertLogs("django.test", level="ERROR"):  # Django logs a failed robust callback
            self.push()

    def test_a_failed_push_names_the_huddle_and_no_person(self):
        line = realtime_push._log_fields(
            {"event": "huddle.ended", "huddleId": "h-1", "participants": self.PEOPLE}
        )
        self.assertIn("huddle=h-1", line)
        self.assertNotIn("u-1", line)


class SettingsTests(SimpleTestCase):
    GOOD = {
        "enabled": True,
        "url": "wss://x.livekit.cloud",
        "api_key": "k",
        "api_secret": "s" * 32,
        "debug": False,
    }

    def test_off_needs_nothing(self):
        _validate_livekit(enabled=False, url="", api_key="", api_secret="", debug=False)

    def test_on_needs_all_three_and_an_encrypted_address(self):
        _validate_livekit(**self.GOOD)
        _validate_livekit(**{**self.GOOD, "url": "https://livekit.example.com"})
        for bad in (
            {"url": ""},
            {"api_key": ""},
            {"api_secret": ""},
            {"url": "x.livekit.cloud"},
            {"url": "wss://"},
            {"url": "ws://livekit.example.com"},
        ):
            with self.subTest(bad=bad), self.assertRaises(ImproperlyConfigured) as error:
                _validate_livekit(**{**self.GOOD, **bad})
            self.assertNotIn("s" * 32, str(error.exception))

    def test_a_plain_address_is_for_development(self):
        _validate_livekit(**{**self.GOOD, "url": "ws://localhost:7880", "debug": True})

    def test_off_by_default(self):
        from django.conf import settings

        self.assertFalse(settings.HUDDLES_ENABLED)
        self.assertGreater(settings.HUDDLES_TEAM_MONTHLY_MINUTES, 0)

    def number(self, value, *, enabled=True):
        return _huddle_number(value, 12, name="HUDDLES_X", enabled=enabled, least=1, most=720)

    def test_the_numbers(self):
        for value, number in (("", 12), ("  ", 12), ("1", 1), (" 720 ", 720)):
            self.assertEqual(self.number(value), number)

    def test_a_number_that_is_none_stops_the_start_with_the_name_of_the_variable(self):
        for value in ("abc", "1.5", "0", "-1", "721"):
            with (
                self.subTest(value=value),
                self.assertRaisesMessage(
                    ImproperlyConfigured, "HUDDLES_X must be a whole number from 1 to 720."
                ),
            ):
                self.number(value)
            self.assertEqual(self.number(value, enabled=False), 12)

    def by_plan(self, value, *, enabled=True):
        return _huddle_minutes_by_plan(value, name="HUDDLES_X", enabled=enabled)

    def test_the_minutes_of_plans(self):
        for value, minutes in (
            ("", {}),
            ("  ", {}),
            ("free=0", {"free": 0}),
            (" free = 60 , core=3000,", {"free": 60, "core": 3000}),
        ):
            with self.subTest(value=value):
                self.assertEqual(self.by_plan(value), minutes)

    def test_every_plan_can_be_named(self):
        value = ",".join(f"{plan}=1" for plan, _label in TIER_CHOICES)
        self.assertEqual(self.by_plan(value), dict.fromkeys(dict(TIER_CHOICES), 1))

    def test_minutes_of_plans_that_are_wrong_stop_the_start(self):
        for value in ("60", "free", "free=", "free=x", "free=-1", "gold=5", "free=1,free=2"):
            with (
                self.subTest(value=value),
                self.assertRaisesMessage(ImproperlyConfigured, "HUDDLES_X must look like"),
            ):
                self.by_plan(value)
            self.assertEqual(self.by_plan(value, enabled=False), {})

    def test_the_start_itself(self):
        """Django really starts, or does not, with these in the environment."""
        on = {
            "HUDDLES_ENABLED": "true",
            "LIVEKIT_URL": "wss://x.livekit.cloud",
            "LIVEKIT_API_KEY": "k",
            "LIVEKIT_API_SECRET": "s" * 32,
        }
        names = (
            "HUDDLES_TEAM_MONTHLY_MINUTES",
            "HUDDLES_END_CALLS_AT_PERCENT",
            "HUDDLES_MAX_CALL_HOURS",
            "HUDDLES_TOTAL_MONTHLY_MINUTES",
            "HUDDLES_WARN_AT_PERCENT",
            "HUDDLES_TEAM_MONTHLY_MINUTES_BY_PLAN",
        )
        empty, bad = dict.fromkeys(names, ""), dict.fromkeys(names, "abc")
        show = "from django.conf import settings as s; print(" + ", ".join(
            f"s.{name}" for name in names
        )
        cases = (
            (empty, "3000 110 12 5000 80 {}"),
            (bad, "3000 110 12 5000 80 {}"),
            ({**on, **empty}, "3000 110 12 5000 80 {}"),
            ({**on, **empty, names[2]: "8"}, "3000 110 8 5000 80 {}"),
            ({**on, **empty, names[3]: "9", names[4]: "70"}, "3000 110 12 9 70 {}"),
            ({**on, **empty, names[5]: "free=0"}, "3000 110 12 5000 80 {'free': 0}"),
            ({**on, **empty, names[0]: "abc"}, names[0]),
            ({**on, **empty, names[1]: "99"}, names[1]),
            ({**on, **empty, names[3]: "-1"}, names[3]),
            ({**on, **empty, names[4]: "101"}, names[4]),
            ({**on, **empty, names[5]: "gold=5"}, names[5]),
        )
        started = [
            subprocess.Popen(
                [sys.executable, "-c", show + ")"],
                env={**os.environ, **env},
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
            )
            for env, _ in cases
        ]
        for process, (env, expected) in zip(started, cases, strict=True):
            said = process.communicate(timeout=120)[0].strip().splitlines()[-1]
            with self.subTest(env=sorted(env)):
                self.assertIn(expected, said)
                self.assertEqual(process.returncode == 0, expected[0].isdigit())
