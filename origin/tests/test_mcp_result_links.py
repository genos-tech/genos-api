"""`link_md`: a paste-ready link on every task, note and milestone an MCP answer names (MIP-2673).

The pure walker (`views/public/mcp/result_links.py`) on the shapes the tools answer with, then the
real endpoint: each link must be one the chip resolver accepts, and with `MCP_RESULT_LINKS` off an
answer, the instructions and the in-app tools are what they were.
"""

from __future__ import annotations

import json
import os
import re
from unittest import mock

from django.test import SimpleTestCase, override_settings
from django.utils import timezone

from origin.models.common.api_key_models import SCOPE_WRITE
from origin.models.task.task_models import TaskMaster
from origin.search_engine.agent.tools import search_kb
from origin.search_engine.agent.tools.blocknote_md import markdown_to_blocks
from origin.search_engine.agent.tools.entity_chips import chip_resolver, resolve_chip
from origin.services import html_note_limits
from origin.views.public.mcp import core_rules, protocol
from origin.views.public.mcp import result_links as links

from .test_mcp_endpoint import McpBase

CHIP = re.compile(r"^\[#[^\[\]\n]+\]\(((?:task|milestone|note:personal|note:task):\d+)\)$")


def on():
    return mock.patch.dict(os.environ, {links.FLAG_ENV: "1"})


def off():
    return mock.patch.dict(os.environ, {links.FLAG_ENV: ""})


def link_of(row, tool="a_tool"):
    return links.add_links(tool, row).get(links.FIELD)


class Rows(SimpleTestCase):
    def test_a_task_is_linked_by_its_display_id_even_when_it_sits_in_a_milestone(self):
        row = {"task_id": 3841, "display_id": "MIP-2673", "title": "Long", "milestone_id": 172}
        self.assertEqual(link_of(row), "[#MIP-2673](task:3841)")

    def test_a_milestone_row_is_linked_as_a_milestone_by_name(self):
        wanted = "[#Q3 launch](milestone:12)"
        base = {"milestone_id": 12, "title": "Q3 launch"}
        for row in (
            base,
            {**base, "task_id": 9, "display_id": "MIP-9", "tasks_total": 4},
            {**base, "task_id": 9, "display_id": "MIP-9", "folder_id": None},
            {**base, "entity_type": "milestone"},
            {**base, "type": "milestone"},
        ):
            with self.subTest(row=row):
                self.assertEqual(link_of(row), wanted)
        created = {"milestone": {**base, "task_id": 9, "display_id": "MIP-9"}}
        self.assertEqual(
            links.add_links("create_task_plan", created)["milestone"][links.FIELD], wanted
        )

    def test_a_note_is_linked_by_title_in_its_family_never_as_its_task(self):
        row = {"note_id": 441, "note_type": "task", "task_id": "3725", "title": "Scorecard"}
        self.assertEqual(link_of(row), "[#Scorecard](note:task:441)")
        row = {"note_id": "7", "note_type": "personal", "title": ""}
        self.assertEqual(link_of(row), "[#Untitled](note:personal:7)")

    def test_a_null_id_is_no_id(self):
        row = {"task_id": 5, "display_id": "A-5", "note_id": None, "milestone_id": None}
        self.assertEqual(link_of(row), "[#A-5](task:5)")

    def test_a_chat_note_and_a_note_without_a_name_get_none(self):
        self.assertIsNone(link_of({"note_id": 1, "note_type": "chat", "title": "T"}))
        self.assertIsNone(link_of({"note_id": 1, "note_type": "task", "thread_id": "x"}))
        self.assertIsNone(link_of({"note_id": 1, "title": "T"}))

    def test_a_task_note_with_no_task_has_none(self):
        note = {"note_id": 9, "note_type": "task", "title": "Spec"}
        self.assertIsNone(link_of({**note, "task_id": None}))
        self.assertIsNone(link_of({**note, "parent_context": {"project_id": 1}}))
        self.assertEqual(
            link_of({**note, "parent_context": {"task_id": "3"}}), "[#Spec](note:task:9)"
        )

    def test_a_folder_listing_note_is_a_personal_note(self):
        out = links.add_links(
            "list_note_folders", {"top_level_notes": [{"note_id": 3, "title": "A"}]}
        )
        self.assertEqual(out["top_level_notes"][0][links.FIELD], "[#A](note:personal:3)")

    def test_a_hit_that_is_not_an_item_is_not_linked_to_the_task_it_names(self):
        for kind in ("chat", "todo", "note_folder"):
            row = {"entity_type": kind, "task_id": 5, "display_id": "A-5", "title": "T"}
            self.assertIsNone(link_of(row), kind)

    def test_what_only_mentions_a_task_is_not_a_task(self):
        self.assertIsNone(link_of({"task_id": 5}))
        self.assertIsNone(link_of({"todo_id": 1, "task_id": 5, "title": "buy milk"}))
        self.assertIsNone(link_of({"display_id": "A-5", "title": "no id"}))
        self.assertIsNone(link_of({"task_id": True, "display_id": "A-5"}))

    def test_a_parent_and_a_dependency_pair_get_their_own_field(self):
        out = links.add_links(
            "t",
            {
                "parent_task_id": 3110,
                "parent_display_id": "MIP-2018",
                "blocker_task_id": 1,
                "blocker_display_id": "A-1",
                "blocked_task_id": None,
                "blocked_display_id": "A-2",
            },
        )
        self.assertEqual(out["parent_link_md"], "[#MIP-2018](task:3110)")
        self.assertEqual(out["blocker_link_md"], "[#A-1](task:1)")
        self.assertNotIn("blocked_link_md", out)

    def test_a_hostile_title_cannot_leave_the_label(self):
        title = "x](https://evil.example) [y\n`z`\\‮" + "a" * 200
        link = link_of({"note_id": 2, "note_type": "personal", "title": title})
        self.assertRegex(link, CHIP)
        label = link[2 : link.index("](")]
        self.assertLessEqual(len(label), links.LABEL_MAX_CHARS)
        self.assertNotIn("‮", label)
        self.assertTrue(label.startswith("x(https://evil.example) y z"), label)

    def test_the_input_is_not_changed_and_a_members_own_fields_are_not_read(self):
        field = {"task_id": 1, "display_id": "A-1"}
        payload = {"rows": [dict(field)], "custom_fields": {"x": dict(field)}}
        out = links.add_links("t", payload)
        self.assertEqual(payload["rows"], [field])
        self.assertEqual(out["rows"][0][links.FIELD], "[#A-1](task:1)")
        self.assertEqual(out["custom_fields"], {"x": field})


APP = "https://app.example"


@override_settings(FRONTEND_BASE_URL=APP + "/")
class Addresses(SimpleTestCase):
    def url(self, row, projects=None, tool="a_tool"):
        return links.add_links(tool, row, projects).get(links.URL_FIELD)

    def test_a_task_is_named_by_id_and_title(self):
        row = {"task_id": 8, "display_id": "MIP-9", "title": "Fix [it]", "project_id": 5}
        self.assertEqual(self.url(row), f"[MIP-9 Fix it]({APP}/workspace/tasks/project/5/task/8)")

    def test_the_project_comes_from_the_loaded_tasks_and_is_never_guessed(self):
        row = {"task_id": 8, "display_id": "MIP-9"}
        self.assertEqual(self.url(row, {8: 5}), f"[MIP-9]({APP}/workspace/tasks/project/5/task/8)")
        self.assertIsNone(self.url(row, {7: 5}))
        self.assertEqual(link_of(row), "[#MIP-9](task:8)")

    def test_a_milestone_by_its_own_project_or_its_backing_task(self):
        want = f"[Q3]({APP}/workspace/tasks/project/5/milestone/12)"
        base = {"milestone_id": 12, "title": "Q3"}
        self.assertEqual(self.url({**base, "project_id": 5}), want)
        row = {**base, "task_id": 9, "display_id": "A-9", "tasks_total": 1}
        self.assertEqual(self.url(row, {9: 5}), want)
        self.assertIsNone(self.url(base))

    def test_notes(self):
        row = {"note_id": 3, "note_type": "personal", "title": "P"}
        self.assertEqual(self.url(row), f"[P]({APP}/workspace/notes/my/3)")
        self.assertEqual(self.url({**row, "space": "team"}), f"[P]({APP}/workspace/notes/team/3)")
        want = f"[S]({APP}/workspace/notes/task/project/5/task/8/note/4)"
        note = {"note_id": 4, "note_type": "task", "title": "S"}
        self.assertEqual(self.url({**note, "task_id": 8, "project_id": 5}), want)
        context = {"parent_context": {"task_id": "8", "project_id": 5}}
        self.assertEqual(self.url({**note, **context}), want)
        path = {"path": "/workspace/notes/task/project/5/task/8/note/4"}
        self.assertEqual(self.url({**note, **path}), want)
        self.assertIsNone(self.url(note))

    def test_a_parent_shares_the_project_and_a_blocker_may_not(self):
        out = links.add_links(
            "t",
            {
                "project_id": 5,
                "parent_task_id": 1,
                "parent_display_id": "A-1",
                "blocker_task_id": 2,
                "blocker_display_id": "B-2",
                "blocked_task_id": 3,
                "blocked_display_id": "A-3",
                "blocked_title": "Later",
            },
            {3: 5},
        )
        self.assertEqual(out["parent_url_md"], f"[A-1]({APP}/workspace/tasks/project/5/task/1)")
        self.assertEqual(
            out["blocked_url_md"], f"[A-3 Later]({APP}/workspace/tasks/project/5/task/3)"
        )
        self.assertNotIn("blocker_url_md", out)

    def test_a_hostile_title_cannot_leave_the_web_label(self):
        row = {"note_id": 2, "note_type": "personal", "title": "x](https://evil.example) [y"}
        self.assertEqual(self.url(row), f"[x(https://evil.example) y]({APP}/workspace/notes/my/2)")
        row["title"] = "Login <https://evil.example> <a href=x>"
        self.assertEqual(
            self.url(row), f"[Login https://evil.example a href=x]({APP}/workspace/notes/my/2)"
        )


class Collecting(McpBase):
    def test_it_notes_tasks_loaded_inside_only_and_reads_nothing_more(self):
        with links.collecting() as projects:
            with self.assertNumQueries(1):
                list(TaskMaster.objects.filter(task_id=self.task.task_id).only("title"))
            self.assertEqual(projects, {})
            list(TaskMaster.objects.filter(task_id=self.task.task_id))
        self.assertEqual(projects, {self.task.task_id: self.project.project_id})
        self.assertIsNone(links._LOADED.get())


class Instructions(SimpleTestCase):
    def test_the_sentence_says_to_name_an_item_by_its_title_not_by_its_id(self):
        """MIP-3045: `link_md` is the ready link; a link such as "[note 669](...)" shows a number
        that only the system knows. This sentence is in the handshake while the switch is on."""
        self.assertIn("`link_md`", links.INSTRUCTION)
        self.assertIn("never name an item by its internal id", links.INSTRUCTION)
        # The core rules carry the clause too (MCP_CORE_RULES), so look at the legacy text alone.
        with mock.patch.dict(os.environ, {core_rules.FLAG_ENV: ""}):
            with on():
                self.assertIn("never name an item by its internal id", protocol.instructions())
            with off():
                self.assertNotIn("internal id", protocol.instructions())

    def test_a_reply_is_told_to_use_the_web_address_before_the_chip_is_named(self):
        """MIP-3229: an answer in a terminal or a chat is outside Genos, where a `task:` target
        opens nothing. The sentence names the reply's form first and limits the chip to saved text."""
        self.assertLess(links.INSTRUCTION.index("`url_md`"), links.INSTRUCTION.index("`link_md`"))
        self.assertIn("In your reply, link items with `url_md`", links.INSTRUCTION)
        self.assertIn("`link_md` only works in text saved in Genos", links.INSTRUCTION)

    def test_off_they_are_what_they_were(self):
        for core, text in (("", protocol.LEGACY_INSTRUCTIONS), ("1", core_rules.INSTRUCTIONS)):
            with off(), mock.patch.dict(os.environ, {core_rules.FLAG_ENV: core}):
                self.assertEqual(protocol.instructions(), text)

    def test_on_the_sentence_is_said_once_and_early(self):
        for core in ("", "1"):
            with mock.patch.dict(os.environ, {core_rules.FLAG_ENV: core}):
                with off():
                    before = protocol.instructions()
                with on():
                    after = protocol.instructions()
            self.assertEqual(after.count(links.INSTRUCTION), 1)
            self.assertEqual(len(after), len(before) + len(links.INSTRUCTION) + (2 if core else 1))
            self.assertLess(after.index(links.INSTRUCTION), 2000)
            self.assertLessEqual(len(after), core_rules.MAX_CHARS)


@override_settings(FRONTEND_BASE_URL=APP)
class OverMcp(McpBase):
    def setUp(self):
        super().setUp()
        self._key(scope=SCOPE_WRITE)

    def _answer(self, name, arguments):
        result = self._result(self._call(name, arguments))
        self.assertFalse(result["isError"], result["content"][0]["text"])
        # Text and structured content say the same.
        text = result["content"][0]["text"]
        self.assertEqual(
            text.count(f'"{links.FIELD}"'),
            json.dumps(result["structuredContent"]).count(f'"{links.FIELD}"'),
        )
        return result["structuredContent"]

    def _opens(self, link):
        """The chip resolver, which the comment and body tools use, takes the target."""
        match = CHIP.match(link)
        self.assertIsNotNone(match, link)
        chip = resolve_chip(match.group(1), team_id=self.team.team_id, user_id=self.user.id)
        self.assertIsNotNone(chip, link)

    def test_tasks_notes_and_milestones_carry_links_that_resolve(self):
        project = self.project.project_id
        task_link = f"[#WRD-7](task:{self.task.task_id})"
        with on():
            task = self._answer("get_task", {"task_id": "WRD-7"})
            self.assertEqual(task[links.FIELD], task_link)
            self._opens(task[links.FIELD])

            listed = self._answer("list_tasks", {"project_id": project})
            self.assertIn(task_link, [t[links.FIELD] for t in listed["tasks"]])

            made = self._answer("create_task", {"title": "New one", "project_id": project})
            self.assertEqual(made[links.FIELD], f"[#{made['display_id']}](task:{made['task_id']})")
            self._opens(made[links.FIELD])

            note = self._answer("create_note", {"title": "Plan [v2]", "note_type": "personal"})
            self.assertEqual(note[links.FIELD], f"[#Plan v2](note:personal:{note['note_id']})")
            self._opens(note[links.FIELD])
            read = self._answer(
                "get_note", {"note_type": "personal", "note_id": str(note["note_id"])}
            )
            self.assertEqual(read[links.FIELD], note[links.FIELD])

            plan = self._answer(
                "create_task_plan",
                {
                    "project_id": project,
                    "milestone": {"title": "Q3 launch"},
                    "tasks": [{"title": "Step one"}],
                },
            )
            milestone = f"[#Q3 launch](milestone:{plan['milestone']['milestone_id']})"
            self.assertEqual(plan["milestone"][links.FIELD], milestone)
            self._opens(milestone)
            self.assertTrue(plan["tasks"][0][links.FIELD].startswith("[#WRD-"))

            rows = self._answer("list_milestones", {"project_id": project})["milestones"]
            self.assertEqual([m[links.FIELD] for m in rows], [milestone])
            summary = self._answer(
                "get_milestone_summary", {"milestone_id": str(plan["milestone"]["milestone_id"])}
            )
            self.assertEqual(summary[links.FIELD], milestone)

    def test_every_linked_row_of_these_tools_has_a_web_address_too(self):
        project = self.project.project_id
        base = f"{APP}/workspace/tasks/project/{project}/"
        self.task.status = "WIP"
        self.task.assignee = self.user
        self.task.due_date = timezone.now().date()
        self.task.save()

        def rows(value):
            if isinstance(value, list):
                for item in value:
                    yield from rows(item)
            elif isinstance(value, dict):
                yield value
                for item in value.values():
                    yield from rows(item)

        def check(name, arguments):
            answer = self._answer(name, arguments)
            linked = 0
            for row in rows(answer):
                for key in [k for k in row if k.endswith(links.FIELD)]:
                    linked += 1
                    url_key = key.removesuffix(links.FIELD) + links.URL_FIELD
                    self.assertIn(url_key, row, f"{name}: {row}")
                    self.assertIn(f"]({base}", row[url_key], name)
            self.assertTrue(linked, name)
            return answer

        with on():
            plan = check(
                "create_task_plan",
                {
                    "project_id": project,
                    "milestone": {"title": "Q3 launch"},
                    "tasks": [{"title": "One"}, {"title": "Two", "blocked_by_indexes": [0]}],
                },
            )
            milestone = str(plan["milestone"]["milestone_id"])
            second = plan["tasks"][1]["display_id"]
            self.assertEqual(
                plan["milestone"][links.URL_FIELD],
                f"[Q3 launch]({base}milestone/{milestone})",
            )
            task = check("get_task", {"task_id": "WRD-7"})
            self.assertEqual(
                task[links.URL_FIELD],
                f"[WRD-7 Fix the login redirect]({base}task/{self.task.task_id})",
            )
            check("create_task", {"title": "Sub", "project_id": project, "parent_task_id": "WRD-7"})
            check("list_tasks", {"project_id": project})
            check("list_my_tasks", {})
            check("get_my_briefing", {})
            check("list_milestones", {"project_id": project})
            check("get_milestone_summary", {"milestone_id": milestone})
            check("list_task_dependencies", {"project_id": project})
            check("get_task_blockers", {"task_id": second})
            check("get_task_history", {"task_id": "WRD-7"})

    @override_settings(HTML_NOTES=True)
    def test_note_writes_carry_both_links(self):
        project, task_id = self.project.project_id, self.task.task_id
        core = mock.patch.object(
            html_note_limits,
            "limits_for",
            return_value=html_note_limits.HTML_NOTE_LIMITS["core"],
        )
        page = "<!doctype html><html><head><title>Page</title></head><body>x</body></html>"
        where = {"note_type": "task", "project_id": project}
        with on(), core:
            for name, extra in (
                ("create_note", {"title": "N"}),
                ("save_html_note", {"html": page}),
            ):
                note = self._answer(name, {**where, "task_id": task_id, **extra})
                url = f"{APP}/workspace/notes/task/project/{project}/task/{task_id}/note/"
                self.assertEqual(
                    note[links.FIELD], f"[#{note['title']}](note:task:{note['note_id']})"
                )
                self.assertEqual(
                    note[links.URL_FIELD], f"[{note['title']}]({url}{note['note_id']})", name
                )
                personal = self._answer(name, {"note_type": "personal", **extra})
                self.assertEqual(
                    personal[links.URL_FIELD],
                    f"[{personal['title']}]({APP}/workspace/notes/my/{personal['note_id']})",
                    name,
                )
            # A replaced page names its note again; the answer then carries no task id.
            saved = self._answer(
                "save_html_note", {"note_type": "task", "note_id": note["note_id"], "html": page}
            )
            self.assertEqual(saved[links.URL_FIELD], note[links.URL_FIELD])

    def test_a_pasted_link_becomes_a_chip_whatever_the_title(self):
        title = "Fix `get_task` *paging* [v2] (draft) <b>"
        with on():
            note = self._answer("create_note", {"title": title, "note_type": "personal"})
        blocks = markdown_to_blocks(
            f"See {note[links.FIELD]} and {note[links.FIELD]}.",
            entity_chip_resolver=chip_resolver(team_id=self.team.team_id, user_id=self.user.id),
        )
        self.assertEqual([n["type"] for n in blocks[0]["content"]].count("hashNote"), 2, blocks)

    def test_a_task_deleted_through_update_task_gets_none(self):
        self._key(scope=SCOPE_WRITE, allow_destructive=True)
        with on():
            gone = self._answer("update_task", {"task_id": "WRD-7", "status": "Deleted"})
        self.assertNotIn(links.FIELD, json.dumps(gone))

    def test_search_hits_carry_links(self):
        hit = {"snippet": "s", "chunks": [], "project_id": self.project.project_id}
        # The real `search()` rows carry only their own ids; the tool adds the others as null.
        results = {
            "results": [
                {
                    **hit,
                    "entity_type": "task",
                    "entity_id": "a",
                    "title": "Retries",
                    "task_id": self.task.task_id,
                },
                {
                    **hit,
                    "entity_type": "note",
                    "entity_id": "b",
                    "title": "Design",
                    "note_id": 4,
                    "note_type": "task",
                    "task_id": "3",
                },
                {
                    **hit,
                    "entity_type": "milestone",
                    "entity_id": "milestone:12",
                    "title": "Launch",
                },
                {**hit, "entity_type": "chat", "entity_id": "c", "title": "general"},
            ]
        }
        with on(), mock.patch.object(search_kb, "search", return_value=results):
            matches = self._answer("search_workspace", {"query": "retries"})["matches"]
        self.assertEqual(
            [m.get(links.FIELD) for m in matches],
            [
                # A task hit gains its display id (MIP-4261), and its link is named by it.
                f"[#WRD-7](task:{self.task.task_id})",
                "[#Design](note:task:4)",
                "[#Launch](milestone:12)",
                None,
            ],
        )

    def test_the_briefing_links_its_rows(self):
        self.task.assignee = self.user
        self.task.status = "WIP"
        self.task.due_date = timezone.now().date()
        self.task.save()
        with on():
            briefing = self._answer("get_my_briefing", {})
        self.assertIn(f"[#WRD-7](task:{self.task.task_id})", json.dumps(briefing))

    def test_off_no_answer_carries_a_link(self):
        for value in ("", "0", "off"):
            with mock.patch.dict(os.environ, {links.FLAG_ENV: value}):
                with mock.patch.object(links, "add_links", side_effect=AssertionError):
                    task = self._answer("get_task", {"task_id": "WRD-7"})
            self.assertNotIn(links.FIELD, json.dumps(task))
            self.assertNotIn(links.URL_FIELD, json.dumps(task))
