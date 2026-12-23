"""MIP-3506: references and web links in the reason of a status change are clickable.

The reason is one line. `#` references to tasks, milestones, projects, notes and chats become the
editor's chips (the writer's reading rights, as in `add_comment`), http(s) links become links, every
other character stays as typed, and a person or a group never becomes a mention: nobody is notified.
"""

from __future__ import annotations

from unittest import mock

from django.db import connection
from django.test.utils import CaptureQueriesContext

from origin.models.chat.unified_models import Activity, Channel, ChannelKind, ChannelMember
from origin.models.common.mention_group_models import MentionGroupMaster, MentionGroupMembers
from origin.models.note.task_note_models import TaskNoteMaster
from origin.models.project.prj_models import ProjectMaster
from origin.models.task.task_models import TaskMaster
from origin.search_engine.agent.tools import ToolContext, entity_chips, entity_links
from origin.search_engine.agent.tools.update_task import UPDATE_TASK
from origin.search_engine.agent.tools.update_tasks_bulk import UPDATE_TASKS_BULK
from origin.services.milestone_service import create_milestone
from origin.services.task_status_reason import post_status_change_comment
from origin.tests.test_mcp_endpoint import McpBase
from origin.tests.test_public_api_v1 import PublicApiBase
from origin.tests.test_status_change_reason import TASKS, comments_of

PREFIX = "Status: Open → Closed: "


def inline(comment):
    return comment.comment_body[0]["content"]


def shown(comment):
    """The line as a reader sees it, with each chip and link told as `{kind:target}`."""
    out = ""
    for node in inline(comment):
        if node["type"] == "text":
            out += node["text"]
        elif node["type"] == "link":
            out += "{link:%s|%s}" % (node["href"], "".join(c["text"] for c in node["content"]))
        elif node["type"] == "hashTask":
            out += "{task:%s}" % node["props"]["taskId"]
        elif node["type"] == "hashProject":
            out += "{project:%s}" % node["props"]["projectId"]
        elif node["type"] == "hashNote":
            out += "{note:%s}" % node["props"]["noteId"]
        elif node["type"] == "hashChat":
            out += "{chat:%s}" % node["props"]["chatId"]
        else:
            out += "{%s}" % node["type"]
    return out


class ReferenceBase(McpBase):
    def setUp(self):
        super().setUp()
        self.ctx = ToolContext(team_id=str(self.team.team_id), user_id=str(self.user.id))
        self.other = TaskMaster.objects.create(
            team=self.team,
            project=self.project,
            reporter=self.user,
            title="The other task",
            status="Open",
            project_task_number=12,
        )
        self.note = TaskNoteMaster.objects.create(
            team=self.team,
            project=self.project,
            task=self.task,
            title="Findings",
            owner=self.user,
            body=[],
        )

    def post(self, reason, task=None):
        with self.captureOnCommitCallbacks(execute=True):
            return post_status_change_comment(
                task_id=(task or self.task).task_id,
                actor_id=str(self.user.id),
                old="Open",
                new="Closed",
                reason=reason,
            )

    def line(self, reason):
        text = shown(self.post(reason))
        self.assertTrue(text.startswith(PREFIX), text)
        return text[len(PREFIX) :]


class ReferencesAndLinks(ReferenceBase):
    def test_every_kind_of_reference_is_a_chip(self):
        milestone = create_milestone(self.project, reporter_id=self.user.id, title="Launch")
        channel = Channel.objects.create(team=self.team, kind=ChannelKind.GM, title="eng")
        ChannelMember.objects.create(channel=channel, user=self.user)
        other = self.other.task_id
        self.assertEqual(self.line(f"[#MIP-1](task:{other}) done"), "{task:%s} done" % other)
        self.assertEqual(self.line(f"[task:{other}]"), "{task:%s}" % other)
        self.assertEqual(self.line("after #WRD-12."), "after {task:%s}." % other)
        self.assertEqual(
            self.line(f"[#M](milestone:{milestone.milestone_id})"),
            "{task:%s}" % milestone.task_id,
        )
        self.assertEqual(
            self.line(f"[#P](project:{self.project.project_id})"),
            "{project:%s}" % self.project.project_id,
        )
        self.assertEqual(
            self.line(f"[#N](note:task:{self.note.note_id})"), "{note:%s}" % self.note.note_id
        )
        self.assertEqual(self.line(f"[#eng](chat:gm:{channel.id})"), "{chat:%s}" % channel.id)

    def test_a_chip_labelled_with_the_display_id_alone_is_compact(self):
        chip = inline(self.post(f"[#WRD-12](task:{self.other.task_id})"))[-1]
        self.assertEqual(chip["props"]["labelMode"], "id")
        self.assertEqual(chip["props"]["title"], "The other task")

    def test_a_reference_with_another_label_is_an_app_link(self):
        self.assertEqual(
            self.line(f"see [the plan](task:{self.other.task_id})"),
            "see {link:/workspace/tasks/project/%s/task/%s|the plan}"
            % (self.project.project_id, self.other.task_id),
        )

    def test_web_links_are_links(self):
        self.assertEqual(
            self.line("merged [PR 7](https://example.com/pull/7), mail [us](mailto:a@example.com)"),
            "merged {link:https://example.com/pull/7|PR 7}, mail {link:mailto:a@example.com|us}",
        )

    def test_other_markdown_stays_as_typed(self):
        for typed in (
            "**not bold** *nor* _this_ ~~nor~~ `code` $x$ # not a heading",
            "- [ ] not a box, > not a quote, | a | b |",
            "handlers[i](event) and [here](/relative/path) and [x](javascript:alert(1))",
            "`[#MIP-1](task:%s)` and `#WRD-12` in code stay" % self.other.task_id,
            "snake_case_name, __init__, a * b * c",
            "[note](note: see below)",
        ):
            with self.subTest(typed=typed):
                self.assertEqual(self.line(typed), typed)

    def test_a_backtick_before_a_link_does_not_lose_the_link(self):
        self.assertEqual(
            self.line("`[` then [PR](https://example.com/1)"),
            "`[` then {link:https://example.com/1|PR}",
        )

    def test_a_url_with_parentheses_is_linked_whole(self):
        for url in (
            "https://example.com/wiki/Foo_(bar)",
            "https://example.com/a_(b)_(c)/d",
        ):
            with self.subTest(url=url):
                self.assertEqual(self.line(f"see [Foo]({url}) now"), "see {link:%s|Foo} now" % url)

    def test_a_web_link_it_cannot_read_whole_stays_as_typed(self):
        for typed in (
            '[x](https://example.com "a title")',
            "[x](https://example.com/a_(b)",
        ):
            with self.subTest(typed=typed):
                self.assertEqual(self.line(typed), typed)

    def test_words_that_only_start_like_a_reference_are_kept(self):
        for typed in (
            "[see](note:12 is still open)",
            "bumped [chat:gpt-4] config, [task:v2] too",
            "[x](user:2 people)",
        ):
            with self.subTest(typed=typed):
                self.assertEqual(self.line(typed), typed)

    def test_an_open_bracket_before_a_link_is_not_part_of_it(self):
        self.assertEqual(
            self.line("range [0, n see [PR](https://example.com/1)"),
            "range [0, n see {link:https://example.com/1|PR}",
        )

    def test_code_inside_a_label_is_kept_as_typed(self):
        self.assertEqual(
            self.line("[`dt.sh` **fix**](https://example.com/1)"),
            "{link:https://example.com/1|`dt.sh` **fix**}",
        )

    def test_the_comment_keeps_the_editors_trailing_paragraph(self):
        body = self.post(f"[task:{self.other.task_id}]").comment_body
        self.assertEqual(len(body), 2)
        self.assertEqual(body[1]["content"], [])


class WhatTheWriterCannotOpen(ReferenceBase):
    def setUp(self):
        super().setUp()
        hidden_project = ProjectMaster.objects.create(
            team=self.team,
            project_name="Hidden plans",
            code="HID",
            owner=self.user2,
            project_system_user=self.user2,
        )
        self.hidden = TaskMaster.objects.create(
            team=self.team,
            project=hidden_project,
            reporter=self.user2,
            title="Secret title",
            status="Open",
            project_task_number=3,
        )
        self.hidden_project = hidden_project

    def test_a_labelled_reference_shows_its_label_only(self):
        for token in (
            f"task:{self.hidden.task_id}",
            f"project:{self.hidden_project.project_id}",
            "task:999999",
            "milestone:999999",
            "note:task:999999",
            "note:personal:999999",
            "todo:2026-01-01:item:1",
        ):
            with self.subTest(token=token):
                self.assertEqual(self.line(f"after [#the thing]({token})."), "after #the thing.")
                self.assertEqual(self.line(f"after [the thing]({token})."), "after the thing.")

    def test_a_bare_reference_shows_no_id(self):
        self.assertEqual(
            self.line(f"after [task:{self.hidden.task_id}] and [note:task:999999]"),
            "after [task] and [note]",
        )

    def test_an_unknown_display_id_stays_as_typed(self):
        self.assertEqual(self.line("after #HID-3 and #ZZZ-9"), "after #HID-3 and #ZZZ-9")

    def test_an_id_too_large_for_the_database_does_not_break_the_change(self):
        huge = "9" * 30
        self.assertEqual(
            self.line(f"[#a](task:{huge}) [#b](note:personal:{huge}) #WRD-{huge} [project:{huge}]"),
            f"#a #b #WRD-{huge} [project]",
        )


class ATaskWithoutATeam(ReferenceBase):
    def test_nothing_is_looked_up_and_the_comment_is_posted(self):
        TaskMaster.objects.filter(pk=self.task.pk).update(team=None)
        self.assertEqual(
            self.line(f"[#x](task:{self.other.task_id}) [PR](https://example.com/1)"),
            "#x {link:https://example.com/1|PR}",
        )


class NobodyIsMentioned(ReferenceBase):
    def setUp(self):
        super().setUp()
        self.group = MentionGroupMaster.objects.create(team=self.team, group_name="design")
        MentionGroupMembers.objects.create(team=self.team, group=self.group, user=self.user2)

    def test_a_person_or_a_group_stays_plain_text_and_notifies_nobody(self):
        me = self.user2.id
        with mock.patch("origin.services.task_comment_fanout.schedule_push_for_activities") as push:
            comment = self.post(
                f"[@Other](user:{me}) [#Other](user:{me}) [user:{me}] "
                f"[@design](group:{self.group.group_id}) [group:{self.group.group_id}] @everyone"
            )
        self.assertEqual(
            shown(comment)[len(PREFIX) :], "@Other #Other [user] @design [group] @everyone"
        )
        blob = repr(comment.comment_body)
        self.assertNotIn("mention", blob)
        self.assertNotIn(str(me), blob)
        self.assertEqual(Activity.objects.filter(recipient=self.user2).count(), 0)
        # The fan-out ran (so it did read the saved body) and pushed nothing to anybody.
        for call in push.call_args_list:
            self.assertEqual(list(call.args[0]), [])


class TheFourPlaces(ReferenceBase):
    def reason(self):
        return f"see [#x](task:{self.other.task_id}) [@o](user:{self.user2.id})"

    def expected(self, old="Open", new="Closed"):
        return "Status: %s → %s: see {task:%s} @o" % (old, new, self.other.task_id)

    def mcp(self, name, arguments):
        self._key()
        with self.captureOnCommitCallbacks(execute=True):
            text, is_error = self._tool_text(self._call(name, arguments))
        self.assertFalse(is_error, text)

    def test_update_task(self):
        self.mcp(
            "update_task",
            {"task_id": self.task.task_id, "status": "Closed", "reason": self.reason()},
        )
        self.assertEqual([shown(c) for c in comments_of(self.task.task_id)], [self.expected()])

    def test_update_tasks_bulk(self):
        self.mcp(
            "update_tasks_bulk",
            {
                "updates": [
                    {
                        "task_id": self.task.task_id,
                        "status": "Closed",
                        "rationale": self.reason(),
                    }
                ]
            },
        )
        self.assertEqual([shown(c) for c in comments_of(self.task.task_id)], [self.expected()])

    def test_the_milestone_tool(self):
        milestone = create_milestone(self.project, reporter_id=self.user.id, title="Launch")
        self.mcp(
            "manage_milestone",
            {
                "action": "update",
                "milestone_id": milestone.milestone_id,
                "status": "Closed",
                "reason": self.reason(),
            },
        )
        self.assertEqual([shown(c) for c in comments_of(milestone.task_id)], [self.expected()])

    def test_the_in_app_assistant(self):
        with self.captureOnCommitCallbacks(execute=True):
            UPDATE_TASK.run(
                {"task_id": self.task.task_id, "status": "Closed", "reason": self.reason()},
                self.ctx,
            )
        self.assertEqual([shown(c) for c in comments_of(self.task.task_id)], [self.expected()])

    def test_the_length_limit_counts_what_was_typed(self):
        reason = f"[#{'x' * 1000}](task:{self.other.task_id})"
        self._key()
        text, is_error = self._tool_text(
            self._call(
                "update_task",
                {"task_id": self.task.task_id, "status": "Closed", "reason": reason},
            )
        )
        self.assertTrue(is_error)
        self.assertIn("too long", text)
        self.assertEqual(comments_of(self.task.task_id), [])


class ThePublicApi(PublicApiBase):
    def test_a_reason_with_a_reference_and_a_link(self):
        other = TaskMaster.objects.create(
            team=self.team,
            project=self.task.project,
            reporter=self.user,
            title="Other",
            status="Open",
            project_task_number=44,
        )
        self._key()
        with self.captureOnCommitCallbacks(execute=True):
            res = self.client.patch(
                f"{TASKS}{self.task.task_id}/",
                {
                    "status": "Closed",
                    "reason": f"[#x](task:{other.task_id}) [PR](https://example.com/1)",
                },
                format="json",
            )
        self.assertEqual(res.status_code, 200, res.content)
        self.assertEqual(
            [shown(c) for c in comments_of(self.task.task_id)],
            [PREFIX + "{task:%s} {link:https://example.com/1|PR}" % other.task_id],
        )


class OneReadPerReferencePerCall(ReferenceBase):
    """A bulk change posts up to 30 reasons: the same reference is read once."""

    def rows(self, count, reason):
        tasks = [
            TaskMaster.objects.create(
                team=self.team,
                project=self.project,
                reporter=self.user,
                assignee=self.user,
                title=f"row {i}",
                status="Open",
                project_task_number=100 + TaskMaster.objects.count(),
            )
            for i in range(count)
        ]
        return tasks, [
            {"task_id": t.task_id, "status": "Closed", "rationale": reason} for t in tasks
        ]

    def run_bulk(self, count, reason):
        tasks, updates = self.rows(count, reason)
        with CaptureQueriesContext(connection) as ctx:
            with self.captureOnCommitCallbacks(execute=True):
                UPDATE_TASKS_BULK.run({"updates": updates}, self.ctx)
        return tasks, len(ctx.captured_queries)

    def reason(self):
        return (
            f"[#a](task:{self.other.task_id}) #WRD-12 [plan](task:{self.other.task_id}) "
            f"[#n](note:task:{self.note.note_id}) [#gone](task:999999)"
        )

    def test_each_reference_is_resolved_once(self):
        with (
            mock.patch.object(
                entity_chips, "resolve_chip", wraps=entity_chips.resolve_chip
            ) as chips,
            mock.patch.object(
                entity_links,
                "resolve_note_entity_link",
                wraps=entity_links.resolve_note_entity_link,
            ) as links,
        ):
            tasks, _ = self.run_bulk(3, self.reason())
        asked = [c.args[0] for c in chips.call_args_list]
        self.assertEqual(sorted(asked), sorted(set(asked)))
        self.assertTrue(asked)
        linked = [c.args[0] for c in links.call_args_list]
        self.assertEqual(sorted(linked), sorted(set(linked)))
        first = shown(comments_of(tasks[0].task_id)[0])
        self.assertIn("{task:%s}" % self.other.task_id, first)
        for task in tasks[1:]:
            self.assertEqual(shown(comments_of(task.task_id)[0]), first)

    def test_references_cost_the_same_queries_for_one_row_and_for_five(self):
        self.run_bulk(1, "plain")  # warm the per-user caches
        extra = {
            count: self.run_bulk(count, self.reason())[1] - self.run_bulk(count, "plain")[1]
            for count in (1, 5)
        }
        self.assertGreater(extra[1], 0)
        self.assertEqual(extra[5], extra[1])
