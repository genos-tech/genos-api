"""The assistant's step list shows a line written for a person (MIP-3758).

A tool's `__summary__` and a tool's refusal are also read by a model: `__summary__` leads the answer a
connected app gets, and a refusal goes back to the assistant. Both stay as the tool wrote them. The
`tool_call_result` / `tool_call_error` events, which only the app reads, carry the person's version:
a summary with no internal id and no instruction for the model, an error with no lone id, and a
`refusal_code` the app words in the person's language.

The tools and the loop are real; only the model is a stub.
"""

from __future__ import annotations

import copy
import dataclasses
import json
import re
import uuid
from datetime import date, timedelta
from unittest import mock

from django.conf import settings
from django.utils import timezone

from origin.models.chat.todo_models import ToDoGroup, ToDoItem
from origin.models.chat.unified_models import ChannelKind
from origin.models.project.prj_models import ProjectMaster, ProjectMembers
from origin.models.task.task_models import TaskComments, TaskMaster
from origin.search_engine.agent import approval_reason, controller, step_lines
from origin.search_engine.agent.model_fence import fence_for_model
from origin.search_engine.agent.tools import REGISTRY, ToolContext, get_app_tool
from origin.search_engine.llm.types import AgentMessage, FunctionCall
from origin.tests.calendar_fakes import FakeGoogle, connect_google, token_for
from origin.tests.test_agent_chat_write_tools import SEND, ChatWriteBase

UUID_RE = re.compile(r"[0-9a-f]{8}-(?:[0-9a-f]{4}-){3}[0-9a-f]{12}")


class StepLineBase(ChatWriteBase):
    def setUp(self):
        super().setUp()
        self.project = ProjectMaster.objects.create(
            team=self.team,
            project_name="Apollo",
            code="APL",
            owner=self.me,
            project_system_user=self.me,
        )
        ProjectMembers.objects.create(team=self.team, project=self.project, attendee=self.me)
        self.task = TaskMaster.objects.create(
            team=self.team, project=self.project, reporter=self.me, title="Ship it", status="Open"
        )

    def call(self, name, args):
        """One call of `name` by a stubbed model, through the real loop and the real tool.

        A write tool runs without its card here: what is under test is what follows the run.
        Returns `(event, what the model reads, what the tool returned)`.
        """
        tool = get_app_tool(name)
        returned: list[dict] = []

        def run(arguments, ctx):
            out = tool.run(arguments, ctx)
            returned.append(copy.deepcopy(out))
            return out

        stand_in = dataclasses.replace(tool, run=run, requires_approval=False, propose=None)
        seen: list = []

        class Model:
            def generate_step(self, messages, *_args, **_kwargs):
                seen[:] = list(messages)
                if len(seen) == 1:
                    yield None, FunctionCall(name=name, args=dict(args))
                else:
                    yield "done", None

        events: list[dict] = []
        real = controller._app_tool
        with (
            mock.patch.object(controller, "_drive_loop", self.real_loop),
            mock.patch.object(controller, "get_model_client", return_value=Model()),
            mock.patch.object(
                controller, "_app_tool", lambda n: stand_in if n == name else real(n)
            ),
            mock.patch.object(controller, "_build_tool_declarations", return_value=[tool]),
        ):
            controller._drive_loop(
                messages=[AgentMessage(role="user", text="go")],
                ctx=self.ctx(),
                emit=events.append,
                run_id=None,
                starting_step=0,
                seen_sources_by_id={},
            )
        (event,) = [e for e in events if e["type"] in ("tool_call_result", "tool_call_error")]
        return event, seen[-1].function_response, returned[0] if returned else None

    def said(self, name, summary, result):
        return step_lines.step_line(name, summary, result, self.ctx())

    def line(self, name, args):
        """The step line of a successful call, after checking the model read the tool's result
        and nothing else."""
        event, read, returned = self.call(name, args)
        self.assertEqual(event["type"], "tool_call_result", event)
        returned.pop("__summary__", None)
        self.assertEqual(read, fence_for_model(returned, name))
        return event["summary"]


class ChatReadLineTests(StepLineBase):
    def test_a_channel_is_named_and_the_tool_summary_is_unchanged(self):
        self.message(self.gm, self.sam, "one")
        self.message(self.gm, self.me, "two")

        event, read, returned = self.call("fetch_chat_thread", {"chat_id": str(self.gm.id)})

        self.assertEqual(event["summary"], 'Loaded 2 messages from "design"')
        # What a connected app's model reads first.
        self.assertEqual(
            returned.pop("__summary__"), f"Loaded 2 messages from channel gm:{self.gm.id}"
        )
        self.assertEqual(read, fence_for_model(returned, "fetch_chat_thread"))

    def test_a_direct_message_is_named_after_the_other_person(self):
        self.message(self.dm, self.sam)

        self.assertEqual(
            self.line("fetch_chat_thread", {"chat_id": str(self.dm.id)}),
            "Loaded 1 message from the chat with sam",
        )

    def test_a_thread(self):
        root = self.message(self.gm, self.sam, "root")
        self.message(self.gm, self.me, "reply", root=root)

        self.assertEqual(
            self.line("fetch_chat_thread", {"chat_id": str(self.gm.id), "thread_id": str(root.id)}),
            'Loaded 2 messages from a thread in "design"',
        )

    def test_older_messages_are_said_without_the_instruction(self):
        self.message(self.gm, self.sam, "one")
        self.message(self.gm, self.sam, "two")

        event, _read, returned = self.call(
            "fetch_chat_thread", {"chat_id": str(self.gm.id), "limit": 1}
        )

        self.assertEqual(event["summary"], 'Loaded 1 message from "design" (older messages exist)')
        self.assertIn("pass next_cursor as `before`", returned["__summary__"])

    def test_a_chat_with_no_messages(self):
        event, _read, returned = self.call("fetch_chat_thread", {"chat_id": str(self.gm.id)})

        self.assertEqual(event["summary"], 'No messages in "design"')
        self.assertEqual(returned["__summary__"], f"Chat gm:{self.gm.id} has no messages.")

    def test_a_chat_without_a_name(self):
        nameless = self.chat(ChannelKind.GM, "", self.me, self.sam)

        self.assertEqual(
            self.line("fetch_chat_thread", {"chat_id": str(nameless.id)}), "No messages in a chat"
        )

    def test_a_chat_that_cannot_be_read_shows_no_id(self):
        other = self.chat(ChannelKind.GM, "private", self.sam, self.ana)

        event, read, _returned = self.call("fetch_chat_thread", {"chat_id": str(other.id)})

        self.assertEqual(event["type"], "tool_call_error")
        self.assertEqual(event["error"], "Chat not found, or you are not a member of it.")
        self.assertEqual(
            read, {"error": f"Chat {other.id} not found, or you are not a member of it."}
        )


class OtherToolLineTests(StepLineBase):
    def test_comments(self):
        parity = mock.patch.dict(settings.SEARCH_ENGINE, {"AGENT_PARITY_TOOLS": True})
        parity.start()
        self.addCleanup(parity.stop)
        label = self.task.display_id
        out = self.line("add_comment", {"task_id": self.task.task_id, "body_text": "hi"})
        self.assertEqual(out, f"Added a comment to task {label}")

        comment_id = TaskComments.objects.get(task_id=self.task.task_id).comment_id
        args = {"task_id": self.task.task_id, "comment_id": comment_id}
        self.assertEqual(
            self.line("update_comment", {**args, "body_text": "hello"}),
            f"Edited a comment on {label}",
        )
        self.assertEqual(
            self.line("update_comment", {**args, "reaction": "👍"}),
            f"Reacted 👍 to a comment on {label}",
        )
        self.assertEqual(self.line("delete_comment", args), f"Deleted a comment on {label}")
        self.assertEqual(
            self.line("delete_comment", args), f"The comment on {label} was already deleted."
        )

    def test_assigning_names_the_task(self):
        label = self.task.display_id
        args = {"task_id": self.task.task_id, "assignee_id": str(self.me.id)}
        self.assertEqual(self.line("assign_task", args), f"Assigned task {label} to ken")
        self.assertEqual(
            self.line("assign_task", {"task_id": self.task.task_id, "assignee_id": "null"}),
            f"Unassigned task {label}",
        )

    def test_notes(self):
        made = self.line(
            "create_note", {"note_type": "personal", "title": "Plan #1", "body_text": "a"}
        )
        self.assertEqual(made, 'Created personal note: "Plan #1"')
        from origin.models.note.personal_note_models import PersonalNoteMaster  # noqa: PLC0415

        note_id = PersonalNoteMaster.objects.get().note_id
        args = {"note_type": "personal", "note_id": note_id}
        self.assertEqual(self.line("fetch_note", args), 'Loaded the note "Plan #1"')
        self.assertEqual(
            self.line("update_note", {**args, "title": "Plan #2"}),
            'Updated the note "Plan #2": title',
        )
        self.assertEqual(
            self.line("update_note", {**args, "title": "Plan #2"}),
            'No changes applied to the note "Plan #2".',
        )

    def test_a_task_note_names_its_task(self):
        out = self.line(
            "create_note",
            {
                "note_type": "task",
                "title": "Notes",
                "body_text": "a",
                "project_id": self.project.project_id,
                "task_id": self.task.task_id,
            },
        )
        self.assertEqual(out, f'Created task note: "Notes" (attached to {self.task.display_id})')

    def test_todos(self):
        group = ToDoGroup.objects.create(team=self.team, user=self.me, local_date=date(2026, 1, 5))
        item = ToDoItem.objects.create(group=group, title="Call #2")

        self.assertEqual(
            self.line("update_todo_item", {"item_id": item.item_id, "is_completed": True}).split(
                " ("
            )[0],
            "Updated todo: Call #2",
        )
        self.assertEqual(
            self.line("delete_todo_item", {"item_id": item.item_id}), "Deleted todo: Call #2"
        )

    def timeline(self, anchor_type, anchor_id, **args):
        with mock.patch.dict(settings.SEARCH_ENGINE, {"AGENT_INAPP_TIMELINE_TOOL": True}):
            return self.line(
                "get_timeline", {"anchor_type": anchor_type, "anchor_id": anchor_id, **args}
            )

    def test_a_task_timeline_names_the_task(self):
        self.line("add_comment", {"task_id": self.task.task_id, "body_text": "hi"})

        out = self.timeline("task", str(self.task.task_id))

        self.assertRegex(out, rf"^Read \d+ events? in the timeline of {self.task.display_id}$")

    def test_a_thread_timeline_quotes_its_first_message(self):
        root = self.message(self.gm, self.sam, "the plan")
        self.message(self.gm, self.me, "reply", root=root)

        self.assertEqual(
            self.timeline("thread", str(root.id)),
            'Read 2 events in the timeline of the thread "the plan"',
        )
        self.assertEqual(
            self.timeline("thread", str(root.id), limit=1),
            'Read 1 event in the timeline of the thread "the plan" (older ones not shown)',
        )

    def test_a_note_timeline_names_the_note(self):
        from origin.models.note.personal_note_models import PersonalNoteMaster  # noqa: PLC0415

        self.line("create_note", {"note_type": "personal", "title": "Plan", "body_text": "a"})
        note_id = PersonalNoteMaster.objects.get().note_id

        out = self.timeline("note", f"personal:{note_id}")

        self.assertRegex(out, r'^(No|Read \d+) events? in the timeline of the note "Plan"$')

    def test_a_dependency_list_names_the_project(self):
        self.assertEqual(
            self.line("list_task_dependencies", {"project_id": self.project.project_id}),
            'Found 0 dependency edge(s) in "Apollo"',
        )

    def test_history_without_the_hint(self):
        args = {"task_id": self.task.task_id, "limit": 1}
        for title in ("a", "b"):
            self.call("update_task", {"task_id": self.task.task_id, "title": title})

        event, _read, returned = self.call("get_task_history", args)

        self.assertTrue(event["summary"].endswith(" (older ones not shown)"), event)
        self.assertTrue(returned["__summary__"].endswith("raise `limit`)"), returned)

    def test_a_new_folder(self):
        out = self.line(
            "manage_note_folder", {"action": "create", "name": "Ideas", "space": "team"}
        )
        self.assertEqual(out, 'Created the Team Notes folder "Ideas". It is private to you')

    def test_a_moved_folder_names_folders_without_their_ids(self):
        def make(name, **args):
            _event, _read, made = self.call(
                "manage_note_folder",
                {"action": "create", "name": name, "space": "personal", **args},
            )
            return made["folder_id"]

        work, later = make("Work"), make("Later (folder 1)")
        plans = make("Plans", parent_folder_id=work)

        self.assertEqual(
            self.line(
                "manage_note_folder",
                {"action": "move", "folder_id": plans, "parent_folder_id": later},
            ),
            'Moved the folder "Plans" from "Work" to "Later (folder 1)". '
            "It is now at Later (folder 1) / Plans",
        )

    def test_calendar_events(self):
        account = connect_google(self.me, "sub-1", "ken@example.com")
        google = FakeGoogle()
        google.events[(token_for(account), "primary", "abc123xyz")] = {
            "id": "abc123xyz",
            "summary": "Standup",
            "start": {"dateTime": "2026-01-05T09:00:00+09:00"},
            "end": {"dateTime": "2026-01-05T09:15:00+09:00"},
        }
        with (
            mock.patch.dict(settings.SEARCH_ENGINE, {"AGENT_PARITY_TOOLS": True}),
            google.patched(),
        ):
            args = {"event_id": "abc123xyz"}
            self.assertEqual(self.line("get_calendar_event", args), 'Read the event "Standup"')
            self.assertEqual(
                self.line("update_calendar_event", {**args, "location": "Room 1"}),
                'Updated the event "Standup": location.',
            )
            self.assertEqual(
                self.line("update_calendar_event", args), "No changes applied to the event."
            )
            listed = self.line(
                "list_calendar_events",
                {"from": "2026-01-05T00:00:00+09:00", "to": "2026-01-06T00:00:00+09:00"},
            )
            self.assertEqual(listed, "Listed 1 event(s).")
            self.assertEqual(self.line("delete_calendar_event", args), "Deleted the event.")
            self.assertEqual(
                self.line(
                    "create_calendar_event",
                    {
                        "summary": "Review",
                        "start_iso": "2026-01-05T10:00:00+09:00",
                        "end_iso": "2026-01-05T11:00:00+09:00",
                        "calendar_id": "team@group.calendar.google.com",
                    },
                ),
                "Created event 'Review'.",
            )


class TemplateLineTests(StepLineBase):
    """Lines of tools whose run needs another service, from the sentences those tools write."""

    def test_a_milestone_without_a_display_id(self):
        result = {"milestone_id": 41, "display_id": None}
        self.assertEqual(
            self.said("manage_milestone", "No changes applied to milestone 41.", result),
            "No changes applied to the milestone.",
        )
        self.assertEqual(
            self.said("delete_milestone", 'Deleted milestone milestone 41 "Q1"', result),
            'Deleted milestone "Q1"',
        )
        self.assertEqual(
            self.said("delete_milestone", "milestone 41 was already deleted.", result),
            "The milestone was already deleted.",
        )

    def test_a_move_from_a_folder_that_is_gone(self):
        result = {"previous_parent_folder_id": 7, "parent_folder_id": None}
        self.assertEqual(
            self.said(
                "manage_note_folder",
                'Moved the folder "A" from folder 7 to the top level. It is now at A',
                result,
            ),
            'Moved the folder "A" from another folder to the top level. It is now at A',
        )

    def test_a_converted_milestone(self):
        self.assertEqual(
            self.said(
                "manage_milestone",
                'Converted WRD-2 "Q1" into a milestone (milestone 41); 3 sub-task(s) are now in it',
                {"milestone_id": 41, "display_id": "WRD-2"},
            ),
            'Converted WRD-2 "Q1" into a milestone; 3 sub-task(s) are now in it',
        )
        self.assertEqual(
            self.said(
                "manage_milestone",
                'Converted milestone 41 "Q1" into the task WRD-2; 3 task(s) stay under it',
                {"converted_milestone_id": 41, "display_id": "WRD-2"},
            ),
            'Converted milestone "Q1" into the task WRD-2; 3 task(s) stay under it',
        )

    def test_a_restored_description(self):
        self.assertEqual(
            self.said(
                "restore_task_body",
                "Restored the description of WRD-2 from history entry 977",
                {"restored_from": 977},
            ),
            "Restored the description of WRD-2 from its history",
        )

    def test_the_folder_list_hints(self):
        self.assertEqual(
            self.said("list_note_folders", "50 note(s) in A; pass next_cursor for more.", {}),
            "50 note(s) in A; there are more.",
        )
        self.assertEqual(
            self.said(
                "list_note_folders",
                "60 folder(s) match. Showing the first 50: add `path` to narrow.",
                {},
            ),
            "60 folder(s) match. Showing the first 50.",
        )

    def test_a_link_that_names_neither(self):
        self.assertEqual(
            self.said(
                "add_task_delivery",
                "Linked PR a/b#3 on WRD-2; check it is the right task: neither the branch nor the "
                "title names WRD-2",
                {"display_id": "WRD-2"},
            ),
            "Linked PR a/b#3 on WRD-2; neither the branch nor the title names WRD-2",
        )

    def test_a_timeline_line_without_a_title(self):
        result = {"anchor": {"anchor_type": "note", "title": None}, "events": [], "older_events": 0}

        self.assertEqual(
            self.said("get_timeline", "ok", result), "No events in the timeline of a note"
        )

    def test_note_comments_and_blocks(self):
        self.assertEqual(
            self.said(
                "comment_on_note",
                f"Started a comment thread on note 12, on text in block {uuid.uuid4()}.",
                {"note_id": 12},
            ),
            "Started a comment thread on a note.",
        )
        for op, line in (
            ("replace", "Replaced a block of a note."),
            ("insert_after", "Added a block to a note."),
            ("delete", "Removed a block from a note."),
        ):
            self.assertEqual(self.said("edit_note_block", "x", {"op": op}), line)

    def test_a_line_that_cannot_be_written_is_left_to_the_app(self):
        """An empty summary shows the tool's name in the person's language."""
        with self.assertLogs("origin.search_engine.agent.step_lines", "ERROR"):
            self.assertEqual(
                self.said("fetch_chat_thread", "Loaded 1 messages from channel gm:x", {}), ""
            )

    def test_every_other_tool_keeps_its_summary(self):
        self.assertEqual(self.said("list_tasks", "Found 2 task(s)", {}), "Found 2 task(s)")

    def test_every_rewritten_tool_exists(self):
        with mock.patch.dict(
            settings.SEARCH_ENGINE,
            {
                "AGENT_PARITY_TOOLS": True,
                "AGENT_INAPP_NOTE_COMMENT_TOOL": True,
                "AGENT_INAPP_NOTE_BLOCK_TOOL": True,
                "AGENT_INAPP_TIMELINE_TOOL": True,
            },
        ):
            for name in step_lines.REWRITTEN:
                self.assertIsNotNone(get_app_tool(name), name)


class PlainWordLineTests(StepLineBase):
    """Lines that name a field, a kind of chat or a next step, said in words (MIP-3758)."""

    def test_a_task_update_names_its_fields(self):
        line = self.line(
            "update_task",
            {"task_id": self.task.task_id, "content_text": "body", "due_date": "2026-03-04"},
        )

        self.assertEqual(line, f"Updated task {self.task.display_id}: description, due date")

    def test_a_cleared_field(self):
        TaskMaster.objects.filter(task_id=self.task.task_id).update(due_date=date(2026, 3, 4))

        line = self.line("update_task", {"task_id": self.task.task_id, "due_date": ""})

        self.assertEqual(line, f"Updated task {self.task.display_id}: due date cleared")

    def test_a_bulk_update_names_its_fields(self):
        line = self.line(
            "update_tasks_bulk",
            {
                "updates": [
                    {
                        "task_id": self.task.task_id,
                        "effort_level": "High",
                        "due_date": "2026-03-04",
                        "rationale": "planning",
                    }
                ]
            },
        )

        self.assertEqual(line, "Updated 1 task(s): 1 due date, 1 effort")

    def test_a_milestone_update_names_its_fields(self):
        summary = "Updated APL-2: effort_level, due_date(cleared)"
        result = {"milestone_id": 5, "display_id": "APL-2"}
        result["changed_fields"] = ["effort_level", "due_date(cleared)"]

        self.assertEqual(
            self.said("manage_milestone", summary, result),
            "Updated APL-2: effort, due date cleared",
        )

    def test_a_milestone_move(self):
        summary = (
            "Moved APL-2 from Apollo to Borealis with 2 task(s); "
            "new display ids, sprint, folder and tags cleared; also changed: due_date"
        )
        result = {"milestone_id": 5, "display_id": "APL-2"}
        result["changed_fields"] = ["project_id", "due_date"]

        self.assertEqual(
            self.said("manage_milestone", summary, result),
            "Moved APL-2 from Apollo to Borealis with 2 task(s); tasks got new ids, and their "
            "sprint, folder and tags were cleared; also changed: due date",
        )

    def test_a_calendar_change_names_its_fields(self):
        result = {"id": "abc", "summary": "Standup"}
        result["changed_fields"] = ["summary", "attendees", "conferenceData"]

        self.assertEqual(
            self.said(
                "update_calendar_event",
                "Updated event abc: summary, attendees, conferenceData.",
                result,
            ),
            'Updated the event "Standup": title, guests, video link.',
        )

    def test_a_milestone_list_without_paging_words(self):
        more = " More follow: pass `next_offset` as `offset`."
        self.assertEqual(
            self.said("list_milestones", "Found 2 milestone(s): A" + more, {}),
            "Found 2 milestone(s): A (more not shown)",
        )
        self.assertEqual(
            self.said(
                "list_milestones",
                "No such folder. `folders` lists the folders that exist.",
                {"folder_not_found": True},
            ),
            "No such folder.",
        )

    def test_a_ranking_says_what_it_counted(self):
        line = self.line("get_project_activity_ranking", {"metric": "task_count"})

        self.assertEqual(line, "Top 1 project(s) by number of tasks: Apollo (1)")

    def test_the_latest_mention_names_the_kind_of_chat(self):
        for code, words in (
            ("dm", "a direct message"),
            ("gm", "a group chat"),
            ("pm", "a project chat"),
            ("mdm", "a group message"),
        ):
            self.assertEqual(
                self.said(
                    "list_my_mentions",
                    f"1 recent mention(s); latest in a {code} chat.",
                    {"mentions": [{"chat_type_label": code}]},
                ),
                f"1 recent mention(s); latest in {words}.",
            )

    def test_members_of_a_direct_message(self):
        line = self.line("list_channel_members", {"channel_id": str(self.dm.id)})

        self.assertEqual(line, "2 member(s) in the chat with sam")

    def test_tags_that_were_not_added(self):
        why = "Unknown tag; call list_note_tags for the names."
        self.assertEqual(
            self.said(
                "create_note",
                f'Created team note #7: "Plan". The tags were not added: {why}',
                {"note_id": 7, "note_type": "team", "tags_error": why},
            ),
            'Created team note: "Plan". The tags were not added',
        )

    def test_a_schedule_without_a_calendar(self):
        for status, words in (
            ("not_connected", "calendar not connected"),
            ("error", "calendar could not be read"),
        ):
            self.assertEqual(
                self.said(
                    "get_my_schedule",
                    f"2026-01-05 → 2026-01-11: 2 task(s) due, calendar: {status}",
                    {"calendar_status": status},
                ),
                f"2026-01-05 → 2026-01-11: 2 task(s) due, {words}",
            )

    def test_blockers_that_cannot_be_seen(self):
        self.assertEqual(
            self.said("get_my_blockers", "2 task(s) blocked; 1 edge(s) redacted", {}),
            "2 task(s) blocked; 1 you can't see",
        )
        self.assertEqual(
            self.said("get_task_blockers", "Task APL-1: blocked by 1, 2 redacted", {}),
            "Task APL-1: blocked by 1, 2 you can't see",
        )

    def test_a_branch_no_task_names(self):
        line = self.line("find_task_by_delivery", {"branch": "feature/x"})

        self.assertEqual(
            line,
            "No task is linked to branch feature/x, and its name has no task id you can see.",
        )

    def test_a_reminder_time_is_written_for_a_person(self):
        soon = (timezone.now() + timedelta(days=2)).strftime("%Y-%m-%dT09:00")

        line = self.line("create_todo_item", {"title": "Call", "remind_at": soon})

        self.assertNotRegex(line, r"\dT\d")
        self.assertRegex(line, r"\(reminder set for \d{4}-\d\d-\d\d \d\d:\d\d\)$")

    def test_a_tool_that_says_nothing_shows_its_name_in_the_app(self):
        self.assertEqual(self.said("list_tasks", "ok", {}), "")


class DecisionLineTests(StepLineBase):
    """Approve, reject and a card that is never made, through the real loop."""

    def test_an_approved_write_shows_the_persons_line_and_the_model_reads_the_result(self):
        run, _card = self.card("add_comment", {"task_id": self.task.task_id, "body_text": "hi"})

        events = self.approve(run)

        (result,) = [e for e in events if e["type"] == "tool_call_result"]
        self.assertEqual(result["summary"], f"Added a comment to task {self.task.display_id}")
        step = run.steps.get()
        self.assertEqual(
            step.summary,
            f"Added comment #{step.result_json['comment_id']} to task {self.task.display_id}",
        )
        self.assertEqual(
            self.replayed[-1].function_response,
            fence_for_model(step.result_json, "add_comment"),
        )

    def test_a_rejection_carries_a_code_and_the_model_reads_what_it_did(self):
        run, _card = self.card("add_comment", {"task_id": self.task.task_id, "body_text": "hi"})

        events = self.events(self.decide(run, "reject"))

        (error,) = [e for e in events if e["type"] == "tool_call_error"]
        self.assertEqual(error["refusal_code"], "rejected")
        self.assertEqual(error["error"], "User rejected this action.")
        self.assertEqual(
            self.replayed[-1].function_response,
            fence_for_model(approval_reason.rejection_result(""), "add_comment"),
        )
        self.assertEqual(run.steps.get().error, "user_rejected")

    def refused(self, tool, args):
        """`(error event, what the model reads)` of a call that gets no card."""
        read: list = []
        real = controller._function_response_turn

        def response(name, payload):
            read.append(payload)
            return real(name, payload)

        with mock.patch.object(controller, "_function_response_turn", side_effect=response):
            _run, events = self.ask(tool, args)
        self.assertEqual([e for e in events if e["type"] == "tool_call_pending_approval"], [])
        (error,) = [e for e in events if e["type"] == "tool_call_error"]
        return error, read[-1]["error"]

    def test_a_chat_card_that_is_never_made_says_why_as_a_code(self):
        mine = self.message(self.gm, self.sam)
        other = self.chat(ChannelKind.GM, "private", self.sam, self.ana)
        for tool, args, code in (
            (SEND, {"chat_id": str(other.id), "body_text": "hi"}, "chat_unavailable"),
            (
                "edit_chat_message",
                {"message_id": str(mine.id), "body_text": "hi"},
                "not_your_message",
            ),
            (SEND, {"chat_id": str(self.gm.id), "body_text": " "}, "not_possible"),
        ):
            with self.subTest(code=code):
                error, read = self.refused(tool, args)
                self.assertEqual(error["refusal_code"], code)
                # `error_code` is for a card that was shown: it is worded as out of date.
                self.assertNotIn("error_code", error)
                self.assertEqual(error["error"], read)

    def test_another_write_that_gets_no_card_has_a_code_too(self):
        error, read = self.refused("add_comment", {"task_id": "NOPE-99999", "body_text": "hi"})

        self.assertEqual(error["refusal_code"], "not_possible")
        self.assertIn("NOPE-99999", read)

    def test_a_read_that_fails_has_no_code(self):
        error, _read = self.refused("fetch_task", {"task_id": "NOPE-99999"})

        self.assertNotIn("refusal_code", error)

    def test_an_id_in_a_refusal_is_not_shown(self):
        stranger = uuid.uuid4()
        error, read = self.refused("edit_chat_message", {"message_id": "x", "body_text": "hi"})
        self.assertEqual(error["error"], read)
        self.assertEqual(
            step_lines.step_error(f"Member {stranger} is not in the chat."),
            "Member is not in the chat.",
        )
        # A tool quotes an id it could not use: the quotes go with it.
        for quoted in (f"'{stranger}'", f'"{stranger}"', f"`{stranger}`", f"({stranger})"):
            with self.subTest(quoted=quoted):
                self.assertEqual(
                    step_lines.step_error(f"User {quoted} not found."), "User not found."
                )
        link = f"https://genosai.dev/workspace/chat/gm/{stranger}"
        self.assertEqual(step_lines.step_error(f"Open {link}"), f"Open {link}")


class CachedLineTests(StepLineBase):
    def test_a_cached_read_shows_the_same_line(self):
        from origin.search_engine.agent import tool_cache  # noqa: PLC0415

        self.message(self.gm, self.sam)
        hit = REGISTRY["fetch_chat_thread"].run(
            {"chat_id": str(self.gm.id)},
            ToolContext(team_id=str(self.team.pk), user_id=str(self.me.id)),
        )
        cached = {"summary": hit.pop("__summary__"), "result": json.loads(json.dumps(hit))}

        events: list[dict] = []

        class Model:
            steps = 0

            def generate_step(self, *_args, **_kwargs):
                Model.steps += 1
                if Model.steps == 1:
                    yield None, FunctionCall(name="fetch_chat_thread", args={"chat_id": "x"})
                else:
                    yield "done", None

        with (
            mock.patch.object(controller, "_drive_loop", self.real_loop),
            mock.patch.object(controller, "get_model_client", return_value=Model()),
            mock.patch.object(tool_cache, "enabled", return_value=True),
            mock.patch.object(tool_cache, "get_cached", return_value=cached),
            mock.patch.object(tool_cache, "store"),
        ):
            controller.run_agent("go", self.ctx(), events.append, session_id=str(uuid.uuid4()))
        (result,) = [e for e in events if e["type"] == "tool_call_result"]
        self.assertEqual(result["summary"], 'Loaded 1 message from "design"')
