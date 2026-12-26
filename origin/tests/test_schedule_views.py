"""Settings > Schedules over REST (MIP-1150).

What matters: it is the member's own and nobody else's (another member's schedule, another
team's, and an unknown id are the same 404); an API key does not manage schedules; the same
rules as the MCP tools (the cap, the checked parameters, the cooldown on "run now") because it
is the same service; the answer is the camelCase shape the page reads; and every refusal is a
sentence in `error`, never a stack trace.
"""

from __future__ import annotations

import os
import uuid
from datetime import timedelta
from unittest import mock

from django.conf import settings
from django.core.cache import cache
from django.test import override_settings
from django.utils import timezone

from origin.models.common.api_key_models import ApiKey, generate_key, hash_key
from origin.models.common.schedule_models import MemberSchedule, MemberScheduleSeed
from origin.models.common.team_models import TeamMaster, TeamMembers
from origin.search_engine.agent.tools.base import ToolContext
from origin.services import schedule_text, schedules
from origin.services.schedule_jobs import JOBS, Job
from origin.services.user_time import user_zone
from origin.tests.test_base import BaseAPITestCase

LIST = "/api/v2/schedules/"


def fake_job(ctx, params):
    return {
        "title": f"Your day ({params.get('day', 'today')})",
        "summary": "Two things.",
        "sections": [{"heading": "Due", "items": [{"text": "one"}, {"text": "two"}]}],
    }


class ScheduleViewBase(BaseAPITestCase):
    def setUp(self):
        super().setUp()
        # These tests are about the page, not about the defaults (MIP-1178): the member was
        # seeded long ago, so a first list creates nothing.
        MemberScheduleSeed.objects.create(user=self.user, team=self.team)
        cache.clear()
        self.addCleanup(cache.clear)
        self.user.timezone = "Asia/Tokyo"
        self.user.save(update_fields=["timezone"])
        patcher = mock.patch.dict(
            JOBS,
            {
                "fake_day": Job(
                    "fake_day",
                    "Fake day",
                    "A job for the tests.",
                    fake_job,
                    {"properties": {"day": {"type": "string", "enum": ["today", "yesterday"]}}},
                )
            },
        )
        patcher.start()
        self.addCleanup(patcher.stop)
        self.authenticate()
        self.team_id = str(self.team.team_id)

    @property
    def q(self) -> str:
        return f"?team_id={self.team_id}"

    def body(self, **over):
        data = {
            "team_id": self.team_id,
            "name": "Morning",
            "job": "fake_day",
            "frequency": "weekdays",
            "timeOfDay": "09:00",
        }
        data.update(over)
        return data

    def create(self, **over):
        # A member's schedules may not be alike (MIP-1201): the first one made here is
        # "Morning" at 09:00, each next one is named and timed apart unless the test says.
        made = self._made = getattr(self, "_made", -1) + 1
        if made:
            over.setdefault("name", f"Morning {made}")
            over.setdefault("timeOfDay", f"09:{made % 60:02d}")
        res = self.client.post(LIST, self.body(**over), format="json")
        self.assertEqual(res.status_code, 201, res.data)
        return res.data["schedule"]

    def ctx2(self):
        return ToolContext(team_id=self.team_id, user_id=str(self.user2.id))

    def theirs(self):
        return schedules.create(
            self.ctx2(),
            name="Theirs",
            job="fake_day",
            params={},
            frequency="daily",
            time_of_day="10:00",
        )


class TestListAndCreate(ScheduleViewBase):
    def test_the_list_carries_the_catalog_the_zone_and_the_limit(self):
        res = self.client.get(LIST + self.q)
        self.assertEqual(res.status_code, 200)
        self.assertEqual(res.data["timeZone"], "Asia/Tokyo")
        self.assertEqual(res.data["limit"], schedules.MAX_SCHEDULES_PER_MEMBER)
        self.assertEqual(res.data["schedules"], [])
        jobs = {j["job"]: j for j in res.data["jobs"]}
        self.assertEqual(jobs["fake_day"]["title"], "Fake day")
        self.assertEqual(jobs["fake_day"]["params"]["day"]["enum"], ["today", "yesterday"])

    def test_no_job_description_tells_the_member_to_type_an_id(self):
        # MIP-1630: the form shows `description` under the Report select, and a member picks a
        # project or a milestone by NAME there. Where an id comes from is for the AI client, in
        # `agent_note` of `list_my_schedules`; the page's job never carries it.
        res = self.client.get(LIST + self.q)
        self.assertEqual(res.status_code, 200)
        jobs = {j["job"]: j for j in res.data["jobs"]}
        self.assertTrue({"project_updates", "milestone_updates"} <= set(jobs))
        for key, job in jobs.items():
            with self.subTest(job=key):
                self.assertNotRegex(job["description"], r"(?i)\bids?\b")
                self.assertNotIn("agent_note", job)
                for name, spec in job["params"].items():
                    self.assertNotRegex(spec.get("description", ""), r"(?i)\bids?\b", name)

    def test_the_list_says_whether_ai_reports_can_run_here(self):
        # MIP-1309: the form hides the AI switch, effort and cost while this is false.
        from origin.services.report_ai import llm  # noqa: PLC0415

        def available(*, operator=True, meter=True, configured=True):
            env = {"REPORT_AI_SENTENCES": "true" if operator else "false"}
            engine = {**settings.SEARCH_ENGINE, "AI_COST_METER": meter}
            with mock.patch.dict(os.environ, env):
                with override_settings(SEARCH_ENGINE=engine):
                    with mock.patch.object(llm, "configured", return_value=configured):
                        res = self.client.get(LIST + self.q)
            self.assertEqual(res.status_code, 200)
            return res.data["aiAvailable"]

        self.assertIs(available(), True)
        self.assertIs(available(operator=False), False, "the operator switch is off")
        self.assertIs(available(meter=False), False, "a call that would not be recorded")
        self.assertIs(available(configured=False), False, "no model credentials here")

    def test_the_list_says_when_the_member_is_out_of_ai_credits(self):
        # MIP-1967: the form shows the AI switch disabled, with the reason, instead of offering it.
        from origin.services.report_ai import llm  # noqa: PLC0415

        def out_of_credits(block):
            with mock.patch.object(llm, "credit_block", return_value=block):
                res = self.client.get(LIST + self.q)
            self.assertEqual(res.status_code, 200)
            return res.data["aiCreditsOut"]

        self.assertIs(out_of_credits(llm.SKIP_NO_CREDITS), True)
        self.assertIs(out_of_credits(""), False)

    def test_a_failing_lookup_reads_as_not_available_and_does_not_fail_the_list(self):
        with mock.patch(
            "origin.services.report_ai.llm.preflight", side_effect=RuntimeError("catalog")
        ):
            res = self.client.get(LIST + self.q)
        self.assertEqual(res.status_code, 200)
        self.assertIs(res.data["aiAvailable"], False)

    def test_a_required_parameter_is_marked_required_in_the_catalog(self):
        # MIP-1216: `required` used to be dropped, so the form kept its own copy of the list.
        job = Job(
            "needs_milestone",
            "Needs a milestone",
            "d",
            fake_job,
            {
                "properties": {
                    "milestone_id": {"type": "integer", "minimum": 1},
                    "hours": {"type": "integer"},
                },
                "required": ["milestone_id"],
            },
        )
        with mock.patch.dict(JOBS, {"needs_milestone": job}):
            res = self.client.get(LIST + self.q)
        self.assertEqual(res.status_code, 200)
        params = {j["job"]: j for j in res.data["jobs"]}["needs_milestone"]["params"]
        self.assertIs(params["milestone_id"]["required"], True)
        self.assertNotIn("required", params["hours"])  # optional ones stay unmarked
        self.assertEqual(params["milestone_id"]["minimum"], 1)  # the rest of the spec is intact
        # The job's own schema was not edited in place.
        self.assertNotIn("required", job.params_schema["properties"]["milestone_id"])
        # A job with no required list marks nothing.
        jobs = {j["job"]: j for j in res.data["jobs"]}
        self.assertNotIn("required", jobs["fake_day"]["params"]["day"])

    def test_two_suggested_schedules_are_offered_and_accepting_one_makes_it_disappear(self):
        # The test registry has no real jobs, so register the two a suggestion names.
        with mock.patch.dict(
            JOBS,
            {
                "what_to_do_today": Job("what_to_do_today", "Today", "d", fake_job, {}),
                "what_you_did": Job(
                    "what_you_did",
                    "Did",
                    "d",
                    fake_job,
                    {"properties": {"day": {"type": "string", "enum": ["today", "yesterday"]}}},
                ),
            },
        ):
            first = self.client.get(LIST + self.q).data["suggestions"]
            self.assertEqual([x["key"] for x in first], ["morning_plan", "evening_recap"])
            self.assertEqual(
                first[0],
                {
                    "key": "morning_plan",
                    "name": "Morning plan",
                    "job": "what_to_do_today",
                    "params": {},
                    "frequency": "daily",
                    "timeOfDay": "09:00",
                },
            )
            # Accepting is an ordinary create from the suggestion's own fields.
            accept = {k: v for k, v in first[0].items() if k != "key"}
            res = self.client.post(LIST, {**accept, "team_id": self.team_id}, format="json")
            self.assertEqual(res.status_code, 201, res.data)
            after = self.client.get(LIST + self.q).data["suggestions"]
            self.assertEqual([x["key"] for x in after], ["evening_recap"])
            # And it is an ordinary schedule: it can be deleted, after which it is offered again.
            self.client.delete(f"{LIST}{res.data['schedule']['id']}/{self.q}")
            again = self.client.get(LIST + self.q).data["suggestions"]
            self.assertEqual(len(again), 2)

    def test_a_schedule_is_created_and_read_back_in_the_pages_shape(self):
        row = self.create(name="What to do", frequency="weekly", weekdays=[0, 2])
        self.assertEqual(
            {k: row[k] for k in ("name", "job", "jobTitle", "when", "frequency", "timeOfDay")},
            {
                "name": "What to do",
                "job": "fake_day",
                "jobTitle": "Fake day",
                "when": "every Monday and Wednesday at 09:00",
                "frequency": "weekly",
                "timeOfDay": "09:00",
            },
        )
        self.assertEqual(row["weekdays"], [0, 2])
        self.assertTrue(row["enabled"])
        self.assertTrue(row["deliverPush"])
        self.assertTrue(row["nextRun"].endswith("+09:00"), row["nextRun"])
        self.assertIsNone(row["lastRun"])
        stored = MemberSchedule.objects.get(pk=row["id"])
        self.assertEqual((stored.user_id, str(stored.team_id)), (self.user.id, self.team_id))
        listed = self.client.get(LIST + self.q).data["schedules"]
        self.assertEqual([s["id"] for s in listed], [row["id"]])
        self.assertFalse([k for k in row if "_" in k], "every key is camelCase")

    def test_monthly_and_once_carry_their_own_fields(self):
        monthly = self.create(frequency="monthly", monthDay=15)
        self.assertEqual(monthly["monthDay"], 15)
        once = self.create(
            frequency="once", runDate=(timezone.now() + timedelta(days=2)).date().isoformat()
        )
        self.assertIn("runDate", once)

    def _run_now_at(self, local_clock: str, sent_time: str):
        """Post a run-now schedule while the member's clock (Tokyo) reads `local_clock`.

        The clock is pinned, so the test does not depend on when it runs (MIP-3393: it failed
        at 03:00 JST, the time the form happened to send)."""
        hour, minute = (int(part) for part in local_clock.split(":"))
        pinned = (
            timezone.now()
            .astimezone(user_zone(self.user))
            .replace(hour=hour, minute=minute, second=0, microsecond=0)
        )
        with mock.patch.object(schedules, "timezone", mock.Mock(now=lambda: pinned)):
            res = self.client.post(
                LIST,
                self.body(name="Right now", frequency="once", timeOfDay=sent_time, runNow=True),
                format="json",
            )
        self.assertEqual(res.status_code, 201, res.data)
        self.assertEqual(
            res.data["run"], {"status": "ok", "error": "", "title": "Your day (today)", "items": 2}
        )
        row = res.data["schedule"]
        self.assertEqual(row["frequency"], "once")
        self.assertIsNone(row["nextRun"])
        self.assertEqual(row["lastStatus"], "ok")
        self.assertIsNotNone(row["lastRun"])
        # The time the form sent is not the time used: it is now, in the member's zone.
        self.assertEqual(row["timeOfDay"], local_clock)
        self.assertNotEqual(row["timeOfDay"], sent_time)
        self.assertEqual(MemberSchedule.objects.count(), 1)

    def test_run_now_makes_a_one_time_schedule_and_runs_it_in_the_same_request(self):
        self._run_now_at("14:25", sent_time="03:00")

    def test_run_now_uses_the_clock_even_when_it_reads_the_default_time_of_day(self):
        # The clock reads 03:00 (the default time of day): the form sends another time.
        self._run_now_at("03:00", sent_time="09:00")

    def test_run_now_is_refused_for_a_recurring_schedule_and_makes_nothing(self):
        res = self.client.post(LIST, self.body(frequency="daily", runNow=True), format="json")
        self.assertEqual(res.status_code, 400, res.data)
        self.assertIn("one-time", res.data["error"])
        self.assertEqual(MemberSchedule.objects.count(), 0)

    def test_run_now_false_or_missing_is_an_ordinary_create(self):
        row = self.create(frequency="daily", runNow=False)
        self.assertNotIn("run", row)
        self.assertIsNotNone(row["nextRun"])

    def test_a_second_schedule_like_the_first_is_refused_in_one_sentence_in_error(self):
        first = self.create(name="Morning plan", timeOfDay="09:00", frequency="daily")
        res = self.client.post(
            LIST,
            self.body(name="Plan again", timeOfDay="09:00", frequency="daily"),
            format="json",
        )
        self.assertEqual(res.status_code, 400, res.data)
        self.assertEqual(
            res.data,
            {
                "error": "You already have 'Morning plan' every day at 09:00, which does the same thing."
            },
        )
        # The same name, whatever the case and the spaces, at another time.
        res = self.client.post(
            LIST,
            self.body(name=" MORNING  plan ", timeOfDay="10:00", frequency="daily"),
            format="json",
        )
        self.assertEqual(res.status_code, 400, res.data)
        self.assertEqual(
            res.data,
            {
                "error": "You already have a schedule called 'Morning plan' "
                "(every day at 09:00). Pick a different name."
            },
        )
        self.assertEqual(MemberSchedule.objects.filter(user=self.user).count(), 1)
        # A different time is another schedule; a PATCH into the first one's name is refused.
        other = self.create(name="Later", timeOfDay="10:00", frequency="daily")
        res = self.client.patch(
            f"{LIST}{other['id']}/{self.q}", {"name": "morning plan"}, format="json"
        )
        self.assertEqual(res.status_code, 400, res.data)
        self.assertIn("Pick a different name", res.data["error"])
        res = self.client.patch(
            f"{LIST}{other['id']}/{self.q}", {"timeOfDay": "09:00"}, format="json"
        )
        self.assertEqual(res.status_code, 400, res.data)
        self.assertIn(first["name"], res.data["error"])
        # Pausing and deleting are never refused for it.
        res = self.client.patch(f"{LIST}{other['id']}/{self.q}", {"enabled": False}, format="json")
        self.assertEqual(res.status_code, 200, res.data)

    def test_accepting_a_suggestion_twice_is_refused_and_it_is_no_longer_offered(self):
        with mock.patch.dict(
            JOBS,
            {"what_to_do_today": Job("what_to_do_today", "Today", "d", fake_job, {})},
        ):
            offered = self.client.get(LIST + self.q).data["suggestions"][0]
            accept = {k: v for k, v in offered.items() if k != "key"}
            body = {**accept, "team_id": self.team_id}
            self.assertEqual(self.client.post(LIST, body, format="json").status_code, 201)
            again = self.client.post(LIST, body, format="json")
            self.assertEqual(again.status_code, 400)
            self.assertIn("You already have 'Morning plan'", again.data["error"])
            # Moved to another time, "Morning plan" is still the member's name for it, so the
            # suggestion is not offered again: accepting it would be refused.
            row = MemberSchedule.objects.get(user=self.user, name="Morning plan")
            MemberSchedule.objects.filter(pk=row.pk).update(time_of_day="08:00")
            offered_now = [x["key"] for x in self.client.get(LIST + self.q).data["suggestions"]]
            self.assertNotIn("morning_plan", offered_now)

    def test_push_is_on_unless_switched_off(self):
        # MIP-1374: a report that nobody is told about goes unread.
        self.assertTrue(self.create()["deliverPush"])
        self.assertFalse(self.create(deliverPush=False)["deliverPush"])

    def test_what_the_service_refuses_is_one_sentence_in_error(self):
        for over, needle in (
            ({"job": "nope"}, "no job called"),
            ({"timeOfDay": "9am"}, "09:30"),
            ({"frequency": "weekly"}, "weekday"),
            ({"params": {"day": "tomorrow"}}, "day"),
            ({"params": {"hours": 3}}, "no parameter"),
            ({"frequency": "sometimes"}, "frequency"),
        ):
            res = self.client.post(LIST, self.body(**over), format="json")
            self.assertEqual(res.status_code, 400, (over, res.data))
            self.assertIn(needle, res.data["error"], over)
            self.assertEqual(set(res.data), {"error"})
        self.assertEqual(MemberSchedule.objects.count(), 0)

    def test_there_is_a_limit_per_member(self):
        for n in range(schedules.MAX_SCHEDULES_PER_MEMBER):
            self.create(name=f"s{n}")
        res = self.client.post(LIST, self.body(name="one more"), format="json")
        self.assertEqual(res.status_code, 429)
        self.assertEqual(res.data["code"], "plan_limit")
        self.assertIn("allows", res.data["error"])

    def test_a_team_is_required_and_must_be_a_uuid(self):
        for res in (
            self.client.get(LIST),
            self.client.get(LIST + "?team_id=nonsense"),
            self.client.post(LIST, {**self.body(), "team_id": None}, format="json"),
        ):
            self.assertEqual(res.status_code, 400)
            self.assertEqual(res.data, {"error": "`team_id` is required."})

    def test_a_team_the_member_is_not_in_cannot_hold_their_schedule(self):
        other = TeamMaster.objects.create(
            team_name="Other", team_email="o@example.com", owner=self.user2
        )
        res = self.client.post(LIST, self.body(team_id=str(other.team_id)), format="json")
        self.assertEqual(res.status_code, 400)
        self.assertEqual(MemberSchedule.objects.count(), 0)

    def test_a_request_without_credentials_is_refused(self):
        self.unauthenticate()
        self.assertIn(self.client.get(LIST + self.q).status_code, (401, 403))

    def test_an_api_key_does_not_manage_schedules(self):
        raw = generate_key()
        ApiKey.objects.create(
            user=self.user, name="k", key_hash=hash_key(raw), prefix=raw[:11], scope="write"
        )
        self.client.credentials(HTTP_AUTHORIZATION=f"ApiKey {raw}")
        self.assertIn(self.client.get(LIST + self.q).status_code, (401, 403))
        self.assertEqual(self.client.post(LIST, self.body(), format="json").status_code, 401)
        self.assertEqual(MemberSchedule.objects.count(), 0)


class TestOwnerOnly(ScheduleViewBase):
    def test_my_list_holds_only_mine(self):
        self.create(name="Mine")
        self.theirs()
        names = [s["name"] for s in self.client.get(LIST + self.q).data["schedules"]]
        self.assertEqual(names, ["Mine"])

    def test_someone_elses_schedule_is_not_found_for_every_call(self):
        other = str(self.theirs().id)
        url = f"{LIST}{other}/"
        calls = [
            self.client.patch(url + self.q, {"name": "stolen"}, format="json"),
            self.client.patch(url + self.q, {"enabled": False}, format="json"),
            self.client.delete(url + self.q),
            self.client.post(f"{url}run/{self.q}"),
        ]
        self.assertEqual([c.status_code for c in calls], [404, 404, 404, 404])
        self.assertEqual({tuple(c.data) for c in calls}, {("error",)})
        mine = MemberSchedule.objects.get(pk=other)
        self.assertEqual((mine.name, mine.enabled), ("Theirs", True))

    def test_the_same_id_in_another_team_is_not_found(self):
        row = self.create()
        other = TeamMaster.objects.create(
            team_name="Other", team_email="o@example.com", owner=self.user
        )
        TeamMembers.objects.create(team=other, attendee=self.user)
        url = f"{LIST}{row['id']}/?team_id={other.team_id}"
        self.assertEqual(self.client.delete(url).status_code, 404)
        self.assertTrue(MemberSchedule.objects.filter(pk=row["id"]).exists())
        listed = self.client.get(f"{LIST}?team_id={other.team_id}").data["schedules"]
        self.assertEqual(listed, [])

    def test_an_unknown_id_is_the_same_not_found(self):
        res = self.client.delete(f"{LIST}{uuid.uuid4()}/{self.q}")
        self.assertEqual((res.status_code, res.data), (404, {"error": "Schedule not found."}))


class TestChangePauseDelete(ScheduleViewBase):
    def setUp(self):
        super().setUp()
        self.row = self.create()
        self.url = f"{LIST}{self.row['id']}/{self.q}"

    def patch(self, **body):
        return self.client.patch(self.url, body, format="json")

    def test_changing_the_time_moves_the_next_run(self):
        before = MemberSchedule.objects.get(pk=self.row["id"]).next_run_at
        res = self.patch(timeOfDay="17:30", name="Evening")
        self.assertEqual(res.status_code, 200, res.data)
        row = res.data["schedule"]
        self.assertEqual((row["timeOfDay"], row["name"]), ("17:30", "Evening"))
        self.assertEqual(row["nextRun"][11:16], "17:30")
        self.assertNotEqual(MemberSchedule.objects.get(pk=self.row["id"]).next_run_at, before)

    def test_pause_and_resume(self):
        paused = self.patch(enabled=False).data["schedule"]
        self.assertFalse(paused["enabled"])
        self.assertIsNone(paused["nextRun"])
        self.assertEqual(paused["pausedReason"], "paused by the member")
        resumed = self.patch(enabled=True).data["schedule"]
        self.assertTrue(resumed["enabled"])
        self.assertIsNotNone(resumed["nextRun"])
        self.assertNotIn("pausedReason", resumed)

    def test_the_pause_comes_as_a_code_beside_the_unchanged_label(self):
        # MIP-1231: `pausedReason` stays the English label (the page matches five of them), and
        # `pausedReasonCode` is the stable code it can key on later.
        expected = {
            "manual": "paused by the member",
            "failures": "paused after repeated failures",
            "left_team": "the member left the team",
            "inactive": "the account is inactive",
            "plan": "the plan does not include scheduled reports",
        }
        for code, label in expected.items():
            with self.subTest(code=code):
                MemberSchedule.objects.filter(pk=self.row["id"]).update(
                    enabled=False, paused_reason=code, next_run_at=None
                )
                listed = self.client.get(LIST + self.q).data["schedules"][0]
                self.assertEqual(
                    (listed["pausedReasonCode"], listed["pausedReason"]), (code, label)
                )

    def test_an_enabled_schedule_has_neither_pause_field(self):
        listed = self.client.get(LIST + self.q).data["schedules"][0]
        self.assertNotIn("pausedReasonCode", listed)
        self.assertNotIn("pausedReason", listed)

    def test_the_connected_ai_app_tools_keep_their_shape(self):
        # The code is REST-only: the MCP tools' dict has not grown a key.
        sched = MemberSchedule.objects.get(pk=self.row["id"])
        sched.enabled, sched.paused_reason = False, "manual"
        out = schedule_text.present(sched, user_zone(self.user))
        self.assertEqual(out["paused_reason"], "paused by the member")
        self.assertNotIn("paused_reason_code", out)

    def test_resuming_forgets_a_pause_from_failures(self):
        MemberSchedule.objects.filter(pk=self.row["id"]).update(
            enabled=False, paused_reason="failures", consecutive_failures=3, next_run_at=None
        )
        self.assertTrue(self.patch(enabled=True).data["schedule"]["enabled"])
        self.assertEqual(MemberSchedule.objects.get(pk=self.row["id"]).consecutive_failures, 0)

    def test_a_change_and_a_pause_in_one_request_both_apply(self):
        row = self.patch(name="Both", enabled=False).data["schedule"]
        self.assertEqual((row["name"], row["enabled"]), ("Both", False))

    def test_changing_nothing_or_a_non_boolean_is_said(self):
        self.assertEqual(self.patch().data["error"], "Nothing to change.")
        self.assertIn("true or false", self.patch(enabled="yes").data["error"])

    def test_a_bad_change_leaves_the_schedule_as_it_was(self):
        res = self.patch(timeOfDay="25:00", name="Changed")
        self.assertEqual(res.status_code, 400)
        stored = MemberSchedule.objects.get(pk=self.row["id"])
        self.assertEqual((stored.time_of_day.hour, stored.name), (9, "Morning"))

    def test_delete(self):
        res = self.client.delete(self.url)
        self.assertEqual(res.status_code, 204)
        self.assertFalse(MemberSchedule.objects.filter(pk=self.row["id"]).exists())
        self.assertEqual(self.client.delete(self.url).status_code, 404)


class TestRunNow(ScheduleViewBase):
    def setUp(self):
        super().setUp()
        self.row = self.create()
        self.run_url = f"{LIST}{self.row['id']}/run/{self.q}"

    def test_it_runs_the_job_and_reports_the_outcome(self):
        res = self.client.post(self.run_url)
        self.assertEqual(res.status_code, 200, res.data)
        self.assertEqual(
            res.data, {"status": "ok", "error": "", "title": "Your day (today)", "items": 2}
        )
        row = self.client.get(LIST + self.q).data["schedules"][0]
        self.assertEqual(row["lastStatus"], "ok")
        self.assertEqual(row["lastResult"], {"title": "Your day (today)", "items": 2})
        self.assertEqual(row["nextRun"], self.row["nextRun"], "run now keeps the next run")

    def test_a_second_run_within_a_minute_is_refused_in_words(self):
        self.client.post(self.run_url)
        res = self.client.post(self.run_url)
        self.assertEqual(res.status_code, 400)
        self.assertIn("Try again in", res.data["error"])

    def test_a_failing_job_is_reported_without_its_text(self):
        def boom(ctx, params):
            raise RuntimeError("secret detail that must not leak")

        with mock.patch.dict(JOBS, {"fake_day": Job("fake_day", "x", "y", boom, {})}):
            with self.assertLogs("origin.schedules", level="WARNING"):
                res = self.client.post(self.run_url)
        self.assertEqual(res.status_code, 200)
        self.assertEqual(res.data["status"], "failed")
        self.assertNotIn("secret detail", str(res.data))
        row = self.client.get(LIST + self.q).data["schedules"][0]
        self.assertEqual(row["lastError"], schedules.RUN_ERROR_SENTENCE)
        self.assertNotIn("secret detail", str(row))

    def test_a_schedule_whose_job_was_removed_says_so(self):
        with mock.patch.dict(JOBS, clear=True):
            row = self.client.get(LIST + self.q).data["schedules"][0]
        self.assertIn("no longer exists", row["problem"])
        self.assertIsNone(row["jobTitle"])
