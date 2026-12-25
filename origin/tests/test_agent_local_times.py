"""`AGENT_LOCAL_TIMES`: the in-app model reads times in the person's own time zone (stubbed model)."""

from __future__ import annotations

from zoneinfo import ZoneInfo

from django.conf import settings
from django.test import SimpleTestCase, override_settings

from origin.models.chat.unified_models import Message
from origin.search_engine.agent import controller, local_times
from origin.search_engine.agent.ask_refs import read_message
from origin.search_engine.agent.model_fence import fence_for_model
from origin.search_engine.models import AgentRun, AgentStep
from origin.tests.ask_ref_fixtures import AskRefWorld, paragraph
from origin.tests.test_agent_resume_flag_pins import NO_DATE, Recorder
from origin.tests.test_agent_resume_system_extra import ResumeBase

TOKYO = ZoneInfo("Asia/Tokyo")


def flag(on: bool):
    return override_settings(SEARCH_ENGINE={**settings.SEARCH_ENGINE, "AGENT_LOCAL_TIMES": on})


class LocalizeTests(SimpleTestCase):
    def one(self, value):
        return local_times.localize(value, TOKYO)

    def test_a_utc_time_becomes_the_local_time_with_its_offset(self):
        self.assertEqual(self.one("2026-12-25T05:00:47+00:00"), "2026-12-25T14:00:47+09:00")
        self.assertEqual(self.one("2026-12-25T20:00:00Z"), "2026-12-26T05:00:00+09:00")
        self.assertEqual(
            self.one("2026-12-25T05:00:47.120411+00:00"), "2026-12-25T14:00:47.120411+09:00"
        )

    def test_another_offset_is_the_same_instant(self):
        self.assertEqual(self.one("2026-12-25T09:00:00-05:00"), "2026-12-25T23:00:00+09:00")

    def test_what_is_not_wholly_a_time_with_an_offset_is_left(self):
        for value in (
            "2026-12-25",
            "2026-12-25T05:00:00",
            "moved on 2026-12-25T05:00:00Z",
            "<workspace_content>2026-12-25T05:00:00Z</workspace_content>",
            "9999-12-31T23:00:00+00:00",
            "2026-13-45T05:00:00Z",
            "",
            7,
            None,
            True,
        ):
            with self.subTest(value=value):
                self.assertEqual(self.one(value), value)

    def test_nested_values_are_converted_on_a_copy(self):
        given = {"events": [{"at": "2026-12-25T00:00:00Z", "n": 1}], "since": None}
        out = self.one(given)
        self.assertEqual(out["events"][0]["at"], "2026-12-25T09:00:00+09:00")
        self.assertEqual(given["events"][0]["at"], "2026-12-25T00:00:00Z")

    def test_no_zone_changes_nothing(self):
        given = {"at": "2026-12-25T00:00:00Z"}
        self.assertIs(local_times.localize(given, None), given)

    def test_the_model_turn(self):
        response = {"title": "T", "at": "2026-12-25T00:00:00Z"}
        plain = controller._function_response_turn("fetch_task", response)
        self.assertEqual(plain.function_response, fence_for_model(response, "fetch_task"))
        local = controller._function_response_turn("fetch_task", response, TOKYO)
        self.assertEqual(local.function_response["at"], "2026-12-25T09:00:00+09:00")
        self.assertEqual(response["at"], "2026-12-25T00:00:00Z")


class Base(Recorder, ResumeBase):
    def set_zone(self, **fields):
        for key, value in fields.items():
            setattr(self.user, key, value)
        self.user.save(update_fields=list(fields))


class ZoneForModelTests(Base):
    def test_off_reads_no_zone(self):
        self.set_zone(timezone="Asia/Tokyo")
        with flag(False), self.assertNumQueries(0):
            self.assertIsNone(local_times.zone_for_model(str(self.user.pk)))

    def test_on_takes_the_reported_zone(self):
        self.set_zone(timezone="Asia/Tokyo")
        with flag(True):
            self.assertEqual(local_times.zone_for_model(str(self.user.pk)), TOKYO)

    def test_on_falls_back_to_the_profile_zone(self):
        self.set_zone(timezone=None, current_location="Asia/Tokyo")
        with flag(True):
            self.assertEqual(local_times.zone_for_model(str(self.user.pk)), TOKYO)

    def test_no_known_zone_leaves_times_as_they_are(self):
        self.set_zone(timezone=None, current_location=None)
        with flag(True):
            self.assertIsNone(local_times.zone_for_model(str(self.user.pk)))
            self.assertIsNone(local_times.zone_for_model(None))


class LoopTests(Base):
    """A run through the real loop: what the model is sent, and what is stored."""

    def run_write(self, *, on: bool):
        self.set_zone(timezone="Asia/Tokyo")
        real = controller.REGISTRY["create_task"]
        run_tool = real.run

        def run(args, ctx):
            return {**run_tool(args, ctx), "at": "2026-12-25T00:00:00+00:00"}

        object.__setattr__(real, "run", run)
        self.addCleanup(object.__setattr__, real, "run", run_tool)
        with flag(on):
            run_id, token = self.ask()
            body = {"run_id": run_id, "approval_token": token, "decision": "approve"}
            self.read(self.client.post("/api/v2/agent/decide/", body, format="json"))
            replayed, _ = controller._rebuild_messages(
                AgentRun.objects.get(run_id=run_id),
                local_times.zone_for_model(str(self.user.pk)),
            )
        sent = [
            m.function_response
            for _s, msgs in self.calls
            for m in msgs
            if m.role == "tool_response"
        ]
        stored = AgentStep.objects.get(run__run_id=run_id, tool_name="create_task").result_json
        return sent, [m.function_response for m in replayed if m.role == "tool_response"], stored

    def test_on_the_model_reads_local_time_and_the_step_keeps_utc(self):
        with override_settings(SEARCH_ENGINE={**settings.SEARCH_ENGINE, **NO_DATE}):
            sent, replayed, stored = self.run_write(on=True)
        self.assertEqual([r["at"] for r in sent], ["2026-12-25T09:00:00+09:00"])
        self.assertEqual([r["at"] for r in replayed], ["2026-12-25T09:00:00+09:00"])
        self.assertEqual(stored["at"], "2026-12-25T00:00:00+00:00")

    def test_off_the_model_reads_what_the_tool_returned(self):
        sent, replayed, _stored = self.run_write(on=False)
        self.assertEqual([r["at"] for r in sent], ["2026-12-25T00:00:00+00:00"])
        self.assertEqual([r["at"] for r in replayed], ["2026-12-25T00:00:00+00:00"])


class OtherModelTextTests(Base):
    def test_the_critique_reads_the_same_times_as_the_answer(self):
        rows = [{"tool_name": "fetch_task", "result": {"at": "2026-12-25T00:00:00Z"}}]
        self.assertIn(
            "2026-12-25T09:00:00+09:00", controller._format_tool_results_for_critique(rows, TOKYO)
        )
        self.assertIn("2026-12-25T00:00:00Z", controller._format_tool_results_for_critique(rows))


class AttachedMessageTests(AskRefWorld):
    """A message attached to an ask says when it was sent, in the prompt."""

    def sent_at(self, *, on: bool) -> str:
        self.a_owner.timezone = "Asia/Tokyo"
        self.a_owner.save(update_fields=["timezone"])
        channel = self.group("g", [self.a_owner])
        message = Message.objects.create(
            channel=channel, sender=self.a_owner, seq=1, body=paragraph("hello")
        )
        with flag(on):
            read = read_message(str(message.id), str(self.team_a.team_id), str(self.a_owner.id))
        return read.sent_at

    def test_on_it_is_local(self):
        self.assertTrue(self.sent_at(on=True).endswith("+09:00"))

    def test_off_it_is_as_stored(self):
        self.assertTrue(self.sent_at(on=False).endswith("+00:00"))
