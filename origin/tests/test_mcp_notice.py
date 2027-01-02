"""The key's owner is told what their AI app did over MCP (MIP-1432).

Pinned here:

  * a creating call (task, task plan, milestone, note, comment, to-do), a status change and the
    deletes of those kinds each make ONE `AI_APP` activity for the key's owner, with the facts in
    `meta`; the small edits, the reads and a no-op make none;
  * one notice per CALL, not per row;
  * the switches (`enable_ai_apps` and `category_settings["ai_app_<kind>"]`) decide whether the row exists at all, and a
    failing notice never fails the write;
  * it pushes (its own category), is not emailed, and an AI app does not read it back as news;
  * every write tool is either in `RULES` or in the list of deliberately silent ones, so a new
    write tool forces the decision.
"""

from __future__ import annotations

import json
import uuid
from unittest import mock

import requests

from origin.models.chat.unified_models import Activity, ActivityType, Channel, ChannelKind
from origin.models.common.api_key_models import SCOPE_WRITE
from origin.models.common.notification_models import NotificationPreference
from origin.models.note.chat_note_models import ChatNoteMaster
from origin.models.note.personal_note_models import PersonalNoteMaster
from origin.models.note.task_note_models import TaskNoteMaster
from origin.models.task.task_models import TaskComments, TaskMaster
from origin.services import ai_app_switches as switches
from origin.services import mcp_notice
from origin.services.email_enqueue import _email_spec
from origin.services.webpush_dispatch import _push_spec
from origin.services.webpush_gating import should_push
from origin.tests.ai_app_defaults import restore_real_defaults
from origin.tests.status_reason_support import with_reason
from origin.tests.test_mcp_endpoint import McpBase
from origin.views.public.mcp import tools as mcp_tools

# The switches added after the migrations that carried an opt-out to an earlier one (0241, 0248):
# the four risky kinds of MIP-2063 and the delete of a task (MIP-4324). Those migrations spell out
# their own keys and know nothing of these.
ADDED_SINCE_THE_CARRIES = frozenset(
    {
        "ai_app_task_deleted",
        "ai_app_note_sharing",
        "ai_app_project_members",
        "ai_app_refusal_burst",
        "ai_app_app_connected",
    }
)


def notices(user):
    return list(
        Activity.objects.filter(recipient=user, activity_type=ActivityType.AI_APP).order_by(
            "ts_created_at"
        )
    )


class NoticeBase(McpBase):
    def setUp(self):
        super().setUp()
        self._key(scope=SCOPE_WRITE, allow_destructive=True)

    def call(self, name, **args):
        if name in ("update_task", "manage_milestone"):
            args = {**with_reason(args), **args}
        text, is_error = self._tool_text(self._call(name, args))
        self.assertFalse(is_error, text)
        return text

    def only(self):
        rows = notices(self.user)
        self.assertEqual(len(rows), 1, [r.meta for r in rows])
        return rows[0]


class WhichCallsNotifyTests(NoticeBase):
    def test_creating_a_task_tells_its_owner_once(self):
        self.call("create_task", project_id=self.project.project_id, title="New thing")
        row = self.only()
        task = TaskMaster.objects.get(title="New thing")
        self.assertEqual(row.recipient_id, self.user.id)
        self.assertEqual(row.actor_id, self.user.id)
        self.assertEqual(row.team_id, self.team.team_id)
        self.assertIsNone(row.channel_id)
        self.assertIsNone(row.message_id)
        self.assertEqual(row.surface_type, 10)
        meta = row.meta
        self.assertEqual((meta["verb"], meta["kind"], meta["count"]), ("created", "task", 1))
        self.assertEqual(meta["tool"], "create_task")
        self.assertEqual(meta["app"], "mcp")  # the API key's name
        self.assertEqual(meta["items"][0]["displayId"], task.display_id)
        self.assertEqual(meta["items"][0]["title"], "New thing")
        self.assertEqual(
            meta["url"], f"/workspace/tasks/project/{self.project.project_id}/task/{task.task_id}"
        )
        self.assertEqual(notices(self.user2), [])

    def test_a_comment_links_the_comment(self):
        self.call("add_comment", task_id=self.task.task_id, body_text="done")
        row = self.only()
        comment = TaskComments.objects.get(task=self.task)
        self.assertEqual((row.meta["verb"], row.meta["kind"]), ("commented", "comment"))
        self.assertTrue(
            row.meta["url"].endswith(f"/task/{self.task.task_id}/comment/{comment.comment_id}")
        )

    def test_a_status_change_notifies_and_another_edit_does_not(self):
        self.call("update_task", task_id=self.task.task_id, priority="High")
        self.assertEqual(notices(self.user), [])
        self.call("update_task", task_id=self.task.task_id, status="Closed")
        row = self.only()
        self.assertEqual((row.meta["verb"], row.meta["status"]), ("status", "Closed"))
        self.assertEqual(row.meta["items"][0]["taskId"], self.task.task_id)

    def test_a_status_set_to_what_it_already_was_is_a_no_op_and_silent(self):
        self.call("update_task", task_id=self.task.task_id, status="Open")
        self.assertEqual(notices(self.user), [])

    def test_a_bulk_status_change_is_one_notice_counting_the_rows(self):
        other = TaskMaster.objects.create(
            team=self.team,
            project=self.project,
            reporter=self.user,
            title="Second",
            status="Open",
            project_task_number=8,
        )
        self.call(
            "update_tasks_bulk",
            updates=[
                {"task_id": self.task.task_id, "status": "WIP", "rationale": "start"},
                {"task_id": other.task_id, "status": "WIP", "rationale": "start"},
            ],
        )
        row = self.only()
        self.assertEqual(
            (row.meta["verb"], row.meta["count"], row.meta["status"]), ("status", 2, "WIP")
        )
        self.assertEqual(len(row.meta["items"]), 2)

    def test_a_bulk_call_that_changes_no_status_is_silent(self):
        self.call(
            "update_tasks_bulk",
            updates=[{"task_id": self.task.task_id, "priority": "High", "rationale": "x"}],
        )
        self.assertEqual(notices(self.user), [])

    def test_a_plan_of_tasks_is_one_notice(self):
        self.call(
            "create_task_plan",
            project_id=self.project.project_id,
            tasks=[{"title": "A"}, {"title": "B"}, {"title": "C"}],
        )
        row = self.only()
        self.assertEqual(
            (row.meta["verb"], row.meta["kind"], row.meta["count"]), ("created", "task", 3)
        )

    def test_a_plan_with_a_new_milestone_is_one_milestone_notice(self):
        self.call(
            "create_task_plan",
            project_id=self.project.project_id,
            milestone={"title": "Launch"},
            tasks=[{"title": "A"}, {"title": "B"}],
        )
        row = self.only()
        self.assertEqual((row.meta["kind"], row.meta["taskCount"]), ("milestone", 2))
        self.assertEqual(row.meta["items"][0]["title"], "Launch")

    def test_a_milestone_is_told_when_made_and_when_its_status_changes(self):
        made = self.call(
            "manage_milestone", action="create", project_id=self.project.project_id, title="M1"
        )
        self.assertIn("M1", made)
        self.assertEqual(self.only().meta["kind"], "milestone")
        milestone_id = self.only().meta["items"][0]["id"]
        self.call("manage_milestone", action="update", milestone_id=milestone_id, priority="High")
        self.assertEqual(len(notices(self.user)), 1)
        self.call("manage_milestone", action="update", milestone_id=milestone_id, status="Closed")
        last = notices(self.user)[-1]
        self.assertEqual((last.meta["verb"], last.meta["status"]), ("status", "Closed"))

    def test_a_note_and_a_to_do_are_told(self):
        self.call("create_note", note_type="personal", title="Spec", content_text="hello")
        self.assertEqual(notices(self.user)[-1].meta["kind"], "note")
        self.call("create_todo_item", title="Call the lawyer")
        last = notices(self.user)[-1]
        self.assertEqual(
            (last.meta["kind"], last.meta["items"][0]["title"]), ("todo", "Call the lawyer")
        )

    def test_deleting_is_told_once_and_deleting_again_is_not(self):
        self.call("add_comment", task_id=self.task.task_id, body_text="oops")
        comment = TaskComments.objects.get(task=self.task)
        before = len(notices(self.user))
        self.call("delete_comment", task_id=self.task.task_id, comment_id=comment.comment_id)
        self.assertEqual(len(notices(self.user)), before + 1)
        self.assertEqual(notices(self.user)[-1].meta["verb"], "deleted")
        self.call("delete_comment", task_id=self.task.task_id, comment_id=comment.comment_id)
        self.assertEqual(len(notices(self.user)), before + 1)

    def test_reads_and_the_small_edits_are_silent(self):
        self.call("list_tasks", project_id=self.project.project_id)
        self.call("get_task", task_id=self.task.task_id)
        self.call("add_project_tag", project_id=self.project.project_id, tag_name="x")
        self.assertEqual(notices(self.user), [])

    def test_a_failed_call_notifies_nobody(self):
        res = self._call("create_task", {"project_id": 999999, "title": "Nope"})
        text, is_error = self._tool_text(res)
        self.assertTrue(is_error, text)
        self.assertEqual(notices(self.user), [])


class TheSwitchAndTheFailureModeTests(NoticeBase):
    def test_the_action_switched_off_makes_no_row_and_the_write_still_happens(self):
        NotificationPreference.objects.create(
            user=self.user, category_settings={"ai_app_task_created": False}
        )
        self.call("create_task", project_id=self.project.project_id, title="Quiet")
        self.assertTrue(TaskMaster.objects.filter(title="Quiet").exists())
        self.assertEqual(notices(self.user), [])

    def test_the_group_switched_off_makes_no_row_for_any_action(self):
        NotificationPreference.objects.create(user=self.user, enable_ai_apps=False)
        self.call("create_task", project_id=self.project.project_id, title="Quiet 2")
        self.call("create_note", note_type="personal", title="Quiet note", content_text="x")
        self.call("create_todo_item", title="Quiet todo")
        self.assertEqual(notices(self.user), [])

    def test_each_action_answers_to_its_own_switch_only(self):
        # "Mute task-created, keep the rest of the tasks": created off, status and comment on.
        NotificationPreference.objects.create(
            user=self.user, category_settings={"ai_app_task_created": False}
        )
        self.call("create_task", project_id=self.project.project_id, title="Muted")
        self.assertEqual(notices(self.user), [])
        self.call("add_comment", task_id=self.task.task_id, body_text="hello")
        self.call("update_task", task_id=self.task.task_id, status="WIP")
        self.assertEqual([a.meta["verb"] for a in notices(self.user)], ["commented", "status"])

    def test_a_note_is_muted_by_action_not_by_kind(self):
        # "Note created" off must not silence "note deleted".
        NotificationPreference.objects.create(
            user=self.user, category_settings={"ai_app_note_created": False}
        )
        self.call("create_note", note_type="personal", title="N", content_text="x")
        self.assertEqual(notices(self.user), [])
        note = PersonalNoteMaster.objects.get(title="N")
        self.call("delete_note", note_id=note.note_id, note_type="personal")
        self.assertEqual(
            [(a.meta["verb"], a.meta["kind"]) for a in notices(self.user)], [("deleted", "note")]
        )

    def test_the_old_single_switch_is_no_longer_read(self):
        # MIP-1432's key. The migration carried it over; a stray copy must not silence anything.
        NotificationPreference.objects.create(user=self.user, category_settings={"ai_app": False})
        self.call("create_task", project_id=self.project.project_id, title="Loud 2")
        self.assertEqual(len(notices(self.user)), 1)

    def test_only_the_risky_actions_start_on(self):
        restore_real_defaults(self)
        self.assertEqual(
            sorted(k for k, on in switches.DEFAULTS.items() if on),
            [
                "ai_app_app_connected",
                "ai_app_comment_deleted",
                "ai_app_milestone_deleted",
                "ai_app_note_deleted",
                "ai_app_note_sharing",
                "ai_app_project_members",
                "ai_app_refusal_burst",
                "ai_app_task_deleted",
                "ai_app_todo_deleted",
            ],
        )
        self.assertEqual(len(switches.KEYS), 18)
        self.assertEqual(len(set(switches.KEYS)), 18)

    def test_on_by_default_and_another_category_does_not_turn_it_off(self):
        NotificationPreference.objects.create(user=self.user, category_settings={"chats": False})
        self.call("create_task", project_id=self.project.project_id, title="Loud")
        self.assertEqual(len(notices(self.user)), 1)

    def test_a_failing_notice_never_fails_the_write(self):
        with mock.patch.object(Activity.objects, "create", side_effect=RuntimeError("db")):
            self.call("create_task", project_id=self.project.project_id, title="Still made")
        self.assertTrue(TaskMaster.objects.filter(title="Still made").exists())

    def test_a_failing_rule_never_fails_the_write(self):
        with mock.patch.dict(mcp_notice.RULES, {"create_task": mock.Mock(side_effect=ValueError)}):
            self.call("create_task", project_id=self.project.project_id, title="Still made 2")
        self.assertTrue(TaskMaster.objects.filter(title="Still made 2").exists())

    def test_the_in_app_agent_does_not_notify(self):
        # It pauses for the member's approval on every write, so they already know.
        from origin.search_engine.agent.tools import REGISTRY, ToolContext  # noqa: PLC0415

        ctx = ToolContext(team_id=str(self.team.team_id), user_id=str(self.user.id))
        REGISTRY["create_task"].run({"project_id": self.project.project_id, "title": "In app"}, ctx)
        self.assertEqual(notices(self.user), [])


class TheOldSwitchIsCarriedOverTests(NoticeBase):
    """MIP-1432's one switch becomes one per action (MIP-1452): `ai_app: false` meant "none"."""

    def carry(self):
        import importlib  # noqa: PLC0415

        from django.apps import apps  # noqa: PLC0415

        module = importlib.import_module("origin.migrations.0241_notification_enable_ai_apps")
        # The table has grown since (0248 carries the opt-out to "note commented"): 0241 itself only
        # ever knew the twelve it spells out, and must not change when the table does.
        self.assertEqual(
            set(module.AI_APP_KEYS),
            set(switches.KEYS) - {"ai_app_note_commented"} - ADDED_SINCE_THE_CARRIES,
        )
        module.carry_the_old_switch(apps, None)
        return module

    def test_a_member_who_turned_it_off_starts_with_every_switch_off(self):
        NotificationPreference.objects.create(
            user=self.user, category_settings={"ai_app": False, "chats": False}
        )
        module = self.carry()
        settings = NotificationPreference.objects.get(user=self.user).category_settings
        self.assertEqual(settings, {"chats": False, **dict.fromkeys(module.AI_APP_KEYS, False)})

    def test_a_member_who_left_it_on_is_untouched(self):
        NotificationPreference.objects.create(
            user=self.user, category_settings={"chats": False, "ai_app": True}
        )
        self.carry()
        settings = NotificationPreference.objects.get(user=self.user).category_settings
        self.assertEqual(settings, {"chats": False, "ai_app": True})


class TheNewSwitchFollowsAnOptOutTests(NoticeBase):
    """0248 (MIP-1669): a member who switched every earlier AI-app notice off starts "note commented"
    off too, instead of getting a new kind of notice they never agreed to."""

    def carry(self):
        import importlib  # noqa: PLC0415

        from django.apps import apps  # noqa: PLC0415

        module = importlib.import_module("origin.migrations.0248_ai_app_note_commented_carry")
        self.assertEqual(
            set(module.EARLIER_KEYS) | {module.NEW_KEY},
            set(switches.KEYS) - ADDED_SINCE_THE_CARRIES,
            "the table (before the switches added since) and the migration agree",
        )
        module.carry_the_opt_out(apps, None)
        return module

    def stored(self, user=None):
        return NotificationPreference.objects.get(user=user or self.user).category_settings

    def test_everything_switched_off_starts_the_new_switch_off(self):
        everything_off = dict.fromkeys(self.carry_keys(), False)
        NotificationPreference.objects.create(
            user=self.user, category_settings={"chats": False, **everything_off}
        )
        self.carry()
        self.assertIs(self.stored()["ai_app_note_commented"], False)
        self.assertIs(self.stored()["chats"], False)

    def test_leaving_even_one_on_keeps_the_default_for_the_new_one(self):
        settings = dict.fromkeys(self.carry_keys(), False)
        settings["ai_app_todo_created"] = True
        NotificationPreference.objects.create(user=self.user, category_settings=settings)
        self.carry()
        self.assertNotIn("ai_app_note_commented", self.stored())

    def test_only_the_default_off_one_being_off_is_not_an_opt_out(self):
        NotificationPreference.objects.create(
            user=self.user, category_settings={"ai_app_note_edited": False}
        )
        self.carry()
        self.assertNotIn("ai_app_note_commented", self.stored())

    def test_a_stored_value_for_the_new_switch_is_never_touched(self):
        settings = {**dict.fromkeys(self.carry_keys(), False), "ai_app_note_commented": True}
        NotificationPreference.objects.create(user=self.user, category_settings=settings)
        self.carry()
        self.assertIs(self.stored()["ai_app_note_commented"], True)

    def test_a_member_with_no_ai_app_settings_is_untouched_and_a_second_run_changes_nothing(self):
        NotificationPreference.objects.create(user=self.user, category_settings={"chats": False})
        NotificationPreference.objects.create(
            user=self.user2, category_settings=dict.fromkeys(self.carry_keys(), False)
        )
        self.carry()
        first = (self.stored(), self.stored(self.user2))
        self.carry()
        self.assertEqual((self.stored(), self.stored(self.user2)), first)
        self.assertEqual(self.stored(), {"chats": False})

    def carry_keys(self):
        import importlib  # noqa: PLC0415

        return importlib.import_module(
            "origin.migrations.0248_ai_app_note_commented_carry"
        ).EARLIER_KEYS


class TheTaskDeleteSwitchFollowsAnOptOutTests(NoticeBase):
    """0366 (MIP-4324): a member who switched every AI-app notice off starts "task deleted" off."""

    def carry(self, **category_settings):
        import importlib  # noqa: PLC0415

        from django.apps import apps  # noqa: PLC0415

        module = importlib.import_module("origin.migrations.0366_ai_app_task_deleted_carry")
        self.assertEqual(
            set(module.EARLIER_KEYS) | set(module.LATER_KEYS) | {module.NEW_KEY},
            set(switches.KEYS),
            "the table and the migration agree",
        )
        off = dict.fromkeys(module.EARLIER_KEYS, False)
        pref, _ = NotificationPreference.objects.update_or_create(
            user=self.user, defaults={"category_settings": {**off, **category_settings}}
        )
        module.carry_the_opt_out(apps, None)
        pref.refresh_from_db()
        return pref.category_settings

    def test_everything_switched_off_starts_the_new_switch_off(self):
        self.assertIs(self.carry()["ai_app_task_deleted"], False)

    def test_one_switch_left_on_keeps_the_default(self):
        self.assertNotIn("ai_app_task_deleted", self.carry(ai_app_todo_created=True))
        self.assertNotIn("ai_app_task_deleted", self.carry(ai_app_note_sharing=True))

    def test_a_stored_value_for_the_new_switch_is_never_touched(self):
        self.assertIs(self.carry(ai_app_task_deleted=True)["ai_app_task_deleted"], True)

    def carry_only(self, category_settings):
        import importlib  # noqa: PLC0415

        from django.apps import apps  # noqa: PLC0415

        module = importlib.import_module("origin.migrations.0366_ai_app_task_deleted_carry")
        pref, _ = NotificationPreference.objects.update_or_create(
            user=self.user, defaults={"category_settings": category_settings}
        )
        module.carry_the_opt_out(apps, None)
        pref.refresh_from_db()
        return pref.category_settings

    def test_switching_off_the_ones_that_start_on_is_switching_everything_off(self):
        # What the page stores for a member who saw only these on and turned each one off.
        shown_on = dict.fromkeys(switches.ON_BY_DEFAULT - {"ai_app_task_deleted"}, False)
        self.assertIs(self.carry_only(shown_on)["ai_app_task_deleted"], False)

    def test_one_of_them_never_touched_keeps_the_default(self):
        shown_on = dict.fromkeys(switches.ON_BY_DEFAULT - {"ai_app_task_deleted"}, False)
        del shown_on["ai_app_app_connected"]
        self.assertNotIn("ai_app_task_deleted", self.carry_only(shown_on))

    def test_a_switch_turned_on_beside_them_keeps_the_default(self):
        shown_on = dict.fromkeys(switches.ON_BY_DEFAULT - {"ai_app_task_deleted"}, False)
        chosen = {**shown_on, "ai_app_task_created": True}
        self.assertNotIn("ai_app_task_deleted", self.carry_only(chosen))


class NoteEditTests(NoticeBase):
    """ "Note edited" (MIP-1452): new, and off until the member turns it on."""

    def setUp(self):
        super().setUp()
        self.call("create_note", note_type="personal", title="Spec", content_text="one")
        self.note_id = self.only().meta["items"][0]["id"]
        Activity.objects.all().delete()

    def edit(self, **args):
        return self.call("update_note", note_id=self.note_id, note_type="personal", **args)

    def test_it_is_off_by_default_so_an_edit_makes_no_notice(self):
        self.edit(content_text="two")
        self.assertEqual(notices(self.user), [])

    def test_switched_on_a_title_or_body_edit_is_told(self):
        NotificationPreference.objects.create(
            user=self.user, category_settings={"ai_app_note_edited": True}
        )
        self.edit(content_text="two")
        self.edit(title="Renamed")
        last = notices(self.user)
        self.assertEqual([(a.meta["verb"], a.meta["kind"]) for a in last], [("edited", "note")] * 2)
        self.assertIn("/workspace/notes/my/", last[0].meta["url"])

    def test_an_edit_that_changes_nothing_is_silent_even_switched_on(self):
        NotificationPreference.objects.create(
            user=self.user, category_settings={"ai_app_note_edited": True}
        )
        self.edit(content_text="one")
        self.assertEqual(notices(self.user), [])

    def test_the_group_master_off_wins_over_note_edited_on(self):
        NotificationPreference.objects.create(
            user=self.user,
            enable_ai_apps=False,
            category_settings={"ai_app_note_edited": True},
        )
        self.edit(content_text="three")
        self.assertEqual(notices(self.user), [])

    def test_the_push_is_filed_under_the_action(self):
        NotificationPreference.objects.create(
            user=self.user, category_settings={"ai_app_note_edited": True}
        )
        self.edit(content_text="four")
        spec = _push_spec(self.only())
        self.assertEqual(spec["category"], "ai_app_note_edited")
        self.assertEqual(spec["title"].split(" edited ", 1)[1], "note Spec")


class WhatTheNoticeDoesDownstreamTests(NoticeBase):
    def row(self):
        self.call("create_task", project_id=self.project.project_id, title="Pushed")
        return self.only()

    def test_it_is_pushed_in_its_own_category_with_the_app_named(self):
        with mock.patch(
            "origin.services.webpush_dispatch.schedule_push_for_activities"
        ) as schedule:
            self.call("create_task", project_id=self.project.project_id, title="Pushed")
        (activities,), _ = schedule.call_args
        spec = _push_spec(activities[0])
        self.assertEqual(spec["category"], "ai_app_task_created")
        self.assertTrue(spec["title"].startswith("mcp created task WRD-"), spec["title"])
        self.assertEqual(spec["body"], "Pushed")
        self.assertIn("/task/", spec["url"])

    def test_push_category_follows_the_action(self):
        for tool, args, expected in (
            (
                "create_note",
                {"note_type": "personal", "title": "N", "content_text": "x"},
                "ai_app_note_created",
            ),
            ("create_todo_item", {"title": "T"}, "ai_app_todo_created"),
            (
                "add_comment",
                {"task_id": self.task.task_id, "body_text": "hi"},
                "ai_app_task_commented",
            ),
            ("update_task", {"task_id": self.task.task_id, "status": "WIP"}, "ai_app_task_status"),
        ):
            Activity.objects.all().delete()
            self.call(tool, **args)
            self.assertEqual(_push_spec(self.only())["category"], expected, tool)

    def test_push_follows_the_same_switches_as_the_row(self):
        for key in switches.KEYS:
            self.assertEqual(should_push(self.user.id, key), switches.DEFAULTS[key], key)
        NotificationPreference.objects.create(
            user=self.user, category_settings={"ai_app_note_deleted": False}
        )
        self.assertFalse(should_push(self.user.id, "ai_app_note_deleted"))
        self.assertTrue(should_push(self.user.id, "ai_app_note_created"))

    def test_push_follows_the_group_master_and_not_the_inbox_group(self):
        pref = NotificationPreference.objects.create(user=self.user, enable_inbox=False)
        self.assertTrue(should_push(self.user.id, "ai_app_task_created"))
        pref.enable_ai_apps = False
        pref.save()
        for key in switches.KEYS:
            self.assertFalse(should_push(self.user.id, key), key)

    def test_it_is_not_emailed(self):
        self.assertIsNone(_email_spec(self.row()))

    def test_an_ai_app_does_not_read_it_back_as_unread_news(self):
        self.row()
        data = json.loads(self.call("list_my_unread")[self.call("list_my_unread").index("{") :])
        self.assertEqual(data["stats"]["unread"], 0)
        self.assertEqual(data["items"], [])
        # Not even counted as something the digest could not place.
        self.assertEqual(data["stats"]["hidden"], {})


class LinksTheModalCanOpenTests(NoticeBase):
    """MIP-1755: the app opens a notice's item in a modal from the `url` alone, so a to-do names its
    day and a task or chat note's link is built from the note itself, whatever the tool answered."""

    def test_a_new_to_do_links_its_day_and_item(self):
        self.call("create_todo_item", title="Call the lawyer", target_date="2026-11-30")
        item = self.only().meta["items"][0]
        self.assertEqual(item["localDate"], "2026-11-30")
        self.assertEqual(item["url"], f"/workspace/todo/2026-11-30/item/{item['id']}")

    def test_a_task_note_links_its_task_when_the_answer_names_none(self):
        note = TaskNoteMaster.objects.create(
            team=self.team, project=self.project, task=self.task, owner=self.user, title="Spec"
        )
        # What `comment_on_note` / `manage_note_sharing` / `edit_note_block` hand over: no task id.
        (item,) = mcp_notice.build_notice(
            "comment_on_note",
            {},
            {"note_id": note.note_id, "note_type": "task", "thread_id": "abc"},
        ).items
        self.assertEqual(
            item["url"],
            f"/workspace/notes/task/project/{self.project.project_id}"
            f"/task/{self.task.task_id}/note/{note.note_id}?comment=abc",
        )
        self.assertEqual(item["taskId"], self.task.task_id)
        self.assertEqual(item["projectId"], self.project.project_id)

    def test_a_chat_note_links_its_chat_and_thread(self):
        channel = Channel.objects.create(team=self.team, kind=ChannelKind.GM, title="Room")
        root = uuid.uuid4()
        note = ChatNoteMaster.objects.create(
            team=self.team,
            owner=self.user,
            chat_type=2,
            channel=channel,
            is_thread=True,
            thread_root_id=root,
            title="Minutes",
        )
        plain = ChatNoteMaster.objects.create(
            team=self.team,
            owner=self.user,
            chat_type=2,
            channel=channel,
            is_thread=False,
            title="Plan",
        )
        for row, thread in ((note, root), (plain, 0)):
            (item,) = mcp_notice.build_notice(
                "create_note", {}, {"note_id": row.note_id, "note_type": "chat", "title": "x"}
            ).items
            self.assertEqual(
                item["url"],
                f"/workspace/notes/chat/gm/{channel.id}/thread/{thread}/note/{row.note_id}",
            )

    def test_a_team_note_links_the_note(self):
        (item,) = mcp_notice.build_notice(
            "create_note", {"note_type": "team"}, {"note_id": 5, "title": "Handbook"}
        ).items
        self.assertEqual(item["url"], "/workspace/notes/my/5")

    def test_a_note_with_no_task_keeps_the_notes_page(self):
        note = TaskNoteMaster.objects.create(
            team=self.team, project=self.project, owner=self.user, title="Loose"
        )
        (item,) = mcp_notice.build_notice(
            "create_note", {}, {"note_id": note.note_id, "note_type": "task", "title": "Loose"}
        ).items
        self.assertEqual(item["url"], "/workspace/notes")


class SentenceTests(NoticeBase):
    def test_english_for_the_push(self):
        item = {"displayId": "QR-2", "title": "T"}
        cases = [
            ({"verb": "created", "kind": "task", "count": 1, "items": [item]}, "created task QR-2"),
            ({"verb": "created", "kind": "task", "count": 15, "items": [item]}, "created 15 tasks"),
            (
                {"verb": "status", "kind": "task", "count": 1, "items": [item], "status": "Closed"},
                "set QR-2 to Closed",
            ),
            (
                {"verb": "status", "kind": "task", "count": 3, "items": [item], "status": "WIP"},
                "set 3 tasks to WIP",
            ),
            (
                {"verb": "status", "kind": "task", "count": 3, "items": [item]},
                "changed the status of 3 tasks",
            ),
            (
                {"verb": "commented", "kind": "comment", "count": 1, "items": [item]},
                "commented on QR-2",
            ),
            (
                {"verb": "deleted", "kind": "note", "count": 1, "items": [{"title": "Spec"}]},
                "deleted note Spec",
            ),
            (
                {"verb": "edited", "kind": "note", "count": 1, "items": [{"title": "Spec"}]},
                "edited note Spec",
            ),
        ]
        for meta, want in cases:
            with self.subTest(want=want):
                self.assertEqual(mcp_notice.sentence(meta), want)


class EveryWriteToolIsDecidedTests(NoticeBase):
    # Writes that deliberately never notify: small edits, settings, the member's own tuning.
    SILENT = {
        # MIP-4344: marks the member's own ask in a chat Done; only they see it.
        "finish_ask",
        # MIP-3285: the answer is a short comment the tool posts itself, which already notifies.
        "record_question_answer",
        # MIP-4107: the app's feed has no wording for a repeat yet, and a change made in the app tells
        # nobody either. No task that exists is touched.
        "manage_task_repeat",
        # MIP-3440: hands out an upload address and changes nothing. The upload runs
        # `save_html_note`, whose rule tells the member.
        "upload_html_note",
        # MIP-2941: a role in a mention group or its members policy; the app's feed has no wording for it
        # yet, so it is silent like the other group-admin changes.
        "manage_group_access",
        "update_comment",
        # A task's file (MIP-1563, offered only while `AGENT_PARITY_TOOLS` is on): left out like the
        # other deletes of a part of a task, until the app's feed has wording for a deleted file.
        "delete_task_attachment",
        "restore_task_body",
        "add_task_delivery",
        "remove_task_delivery",
        "update_task_dependencies",
        "assign_task",
        "update_todo_item",
        "create_calendar_event",
        "update_calendar_event",
        "delete_calendar_event",
        "manage_sprint",
        "delete_sprint",
        "manage_project",
        # (`manage_project_members`, `approve_join_request` and `manage_note_sharing` left this
        # list in MIP-2063: who is in a project and who can open a note are risky kinds.)
        "add_project_tag",
        "manage_project_labels",
        "decline_join_request",
        "manage_note_folder",
        "favorite_note",
        "delete_note_folder",
        # (`comment_on_note` and `reply_to_note_comment` left this list in MIP-1669: a comment an AI app
        # writes on a note tells the key's owner, as a task comment does; resolving stays silent.)
        "resolve_note_comment",
        # The task-body thread tools (MIP-1863) send no notice in this version: a comment on a task
        # body reaches no activity surface yet (no surface type for it), so none is owed.
        "comment_on_task_body",
        "reply_to_task_body_comment",
        "resolve_task_body_comment",
        "restore_note_version",
        "set_item_importance",
        "tune_my_importance",
        "forget_my_memory",
        "create_my_schedule",
        "update_my_schedule",
        "delete_my_schedule",
        "run_my_schedule",
        # A draft is private to the member until they send it, and nothing is notified (MIP-3520).
        "create_chat_draft",
    }

    def test_every_write_tool_is_a_rule_or_deliberately_silent(self):
        writes = {t.name for t in mcp_tools.CATALOG if t.write}
        rules = set(mcp_notice.RULES)
        self.assertEqual(rules - writes, set(), "a rule names a tool that is not a write tool")
        self.assertEqual(
            writes - rules - self.SILENT,
            set(),
            "a new write tool: add a rule to mcp_notice.RULES, or add it to SILENT here",
        )
        self.assertEqual(rules & self.SILENT, set())
        self.assertEqual(self.SILENT - writes, set(), "SILENT names a tool that is gone")


class LiveDeliveryTests(NoticeBase):
    """The notice reaches the member's open app now, through genos-sockets (best effort)."""

    SETTINGS = {"SOCKETS_INTERNAL_URL": "http://sockets.test", "SOCKETS_INTERNAL_SECRET": "s"}

    def test_a_notice_is_posted_to_sockets_after_commit(self):
        with (
            self.settings(**self.SETTINGS),
            mock.patch("origin.services.realtime_push._post", return_value=True) as post,
        ):
            with self.captureOnCommitCallbacks(execute=True):
                self.call("create_task", project_id=self.project.project_id, title="Live")
        row = self.only()
        # The task's chat card is announced too (MIP-1459); this is about the notice's own push.
        (payload, path, what), _ = next(
            c for c in post.call_args_list if c.args[1] == "/internal/broadcast/activity"
        )
        self.assertEqual((path, what), ("/internal/broadcast/activity", "activity"))
        self.assertEqual(payload["userId"], str(self.user.id))
        sent = payload["activity"]
        self.assertEqual(sent["id"], str(row.id))
        self.assertEqual(sent["activityType"], 6)
        self.assertEqual(sent["recipientUserId"], str(self.user.id))
        self.assertEqual(sent["surfaceType"], 10)
        self.assertEqual(sent["meta"]["verb"], "created")
        self.assertIsNone(sent["channelId"])
        self.assertIsNone(sent["message"])

    def test_nothing_is_sent_before_the_commit(self):
        with (
            self.settings(**self.SETTINGS),
            mock.patch("origin.services.realtime_push._post", return_value=True) as post,
        ):
            self.call("create_task", project_id=self.project.project_id, title="Early")
            post.assert_not_called()

    def test_without_a_sockets_url_nothing_is_sent_and_the_row_still_exists(self):
        with (
            self.settings(SOCKETS_INTERNAL_URL="", SOCKETS_INTERNAL_SECRET="s"),
            mock.patch("origin.services.realtime_push._post") as post,
        ):
            with self.captureOnCommitCallbacks(execute=True):
                self.call("create_task", project_id=self.project.project_id, title="Offline")
        post.assert_not_called()
        self.assertEqual(len(notices(self.user)), 1)

    def test_a_sockets_outage_costs_the_live_update_only(self):
        with (
            self.settings(**self.SETTINGS),
            mock.patch(
                "origin.services.realtime_push.session.post",
                side_effect=requests.ConnectionError("down"),
            ),
        ):
            with self.captureOnCommitCallbacks(execute=True):
                self.call("create_task", project_id=self.project.project_id, title="Down")
        self.assertTrue(TaskMaster.objects.filter(title="Down").exists())
        self.assertEqual(len(notices(self.user)), 1)

    def test_a_switched_off_notice_is_not_announced_either(self):
        NotificationPreference.objects.create(user=self.user, enable_ai_apps=False)
        with (
            self.settings(**self.SETTINGS),
            mock.patch("origin.services.realtime_push._post", return_value=True) as post,
        ):
            with self.captureOnCommitCallbacks(execute=True):
                self.call("create_task", project_id=self.project.project_id, title="Muted")
        # No activity push: the task's chat card is announced (MIP-1459), the notice is not.
        self.assertEqual(
            [c for c in post.call_args_list if c.args[1] == "/internal/broadcast/activity"], []
        )
