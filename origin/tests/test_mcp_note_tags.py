"""The `tags` argument of `create_note` / `update_note` and the `tags` of `get_note` over MCP (MIP-3276).

What is pinned:

- `create_note` takes tag NAMES and puts them on the note, whatever its kind; a name the team has not
  got becomes a new tag, and "decision" is the team's "Decision";
- `update_note` REPLACES the tags (`[]` clears them), leaves them alone when `tags` is left out, and a
  call that changes only the tags works, takes the note's write role, and is refused on a note the
  caller may only read or that lives in an archived project;
- a bad `tags` value is refused before anything is written;
- `get_note` answers with the tags by name;
- the argument exists on MCP only: the in-app model's declarations of the two tools are what they were.
"""

from __future__ import annotations

import json
from unittest import mock

from django.utils import timezone

from origin.models.chat.unified_models import Channel, ChannelKind, ChannelMember
from origin.models.common.api_key_models import SCOPE_WRITE
from origin.models.note.chat_note_models import ChatNoteMaster
from origin.models.note.common_note_models import NotePermissionMaster, NoteTag, NoteTagLink
from origin.models.note.personal_note_models import PersonalNoteMaster
from origin.models.note.task_note_models import TaskNoteMaster
from origin.models.project.prj_models import ProjectMaster
from origin.search_engine.agent.controller import _build_tool_declarations
from origin.search_engine.agent.tools import REGISTRY
from origin.tests.test_mcp_endpoint import McpBase
from origin.views.public.mcp import tools


class Base(McpBase):
    def setUp(self):
        super().setUp()
        self._key(scope=SCOPE_WRITE)
        patcher = mock.patch(
            "origin.search_engine.agent.tools.update_note.push_note_body_now", return_value=None
        )
        patcher.start()
        self.addCleanup(patcher.stop)

    def run_tool(self, name, **args):
        return self._tool_text(self._call(name, args))

    def ok(self, name, **args):
        text, is_error = self.run_tool(name, **args)
        self.assertFalse(is_error, text)
        return json.loads(text[text.index("{") :])

    def refused(self, name, **args):
        text, is_error = self.run_tool(name, **args)
        self.assertTrue(is_error, text)
        return text

    def names(self, note_type, note_id):
        return sorted(
            NoteTagLink.objects.filter(note_type=note_type, note_id=note_id).values_list(
                "tag__name", flat=True
            )
        )

    def make(self, **extra):
        args = {"note_type": "personal", "title": "Decision: use Postgres", "content_text": "why"}
        args.update(extra)
        return self.ok("create_note", **args)

    def other_users_note(self, role):
        note = PersonalNoteMaster.objects.create(team=self.team, owner=self.user2, title="Theirs")
        NotePermissionMaster.objects.create(
            team=self.team, user=self.user2, note_id=note.note_id, note_type=1, role_id=1
        )
        NotePermissionMaster.objects.create(
            team=self.team, user=self.user, note_id=note.note_id, note_type=1, role_id=role
        )
        return note


class CreateTests(Base):
    def test_a_decision_note_is_tagged_decision(self):
        made = self.make(tags=["Decision"])
        self.assertEqual(made["tags"], ["Decision"])
        self.assertEqual(self.names(1, made["note_id"]), ["Decision"])

    def test_names_match_any_case(self):
        made = self.make(tags=["decision", "PLAN", "plan"])
        self.assertEqual(self.names(1, made["note_id"]), ["Decision", "Plan"])
        # One "Decision" for the team, the seeded one.
        self.assertEqual(NoteTag.objects.filter(team=self.team, name__iexact="decision").count(), 1)

    def test_a_tag_the_team_added_in_the_app_is_a_tag(self):
        NoteTag.objects.create(team=self.team, name="Retro", created_by=self.user)
        made = self.make(tags=["retro"])
        self.assertEqual(self.names(1, made["note_id"]), ["Retro"])

    def test_an_unknown_name_is_refused_with_the_tags_there_are_and_no_note_is_made(self):
        text = self.refused(
            "create_note", note_type="personal", title="Nope", content_text="x", tags=["Retro"]
        )
        self.assertIn("'Retro'", text)
        self.assertIn("Decision, Findings, Plan", text)
        self.assertIn("Nothing was changed", text)
        self.assertFalse(PersonalNoteMaster.objects.exists())
        # No tag was made either: asking for one is not how the vocabulary grows.
        self.assertFalse(NoteTag.objects.filter(name="Retro").exists())

    def test_one_unknown_name_among_known_ones_refuses_the_whole_call(self):
        self.refused(
            "create_note",
            note_type="personal",
            title="Nope",
            content_text="x",
            tags=["Decision", "Retro"],
        )
        self.assertFalse(PersonalNoteMaster.objects.exists())
        self.assertFalse(NoteTagLink.objects.exists())

    def test_without_tags_the_note_has_none_and_the_vocabulary_is_untouched(self):
        made = self.make()
        self.assertNotIn("tags", made)
        self.assertFalse(NoteTagLink.objects.exists())
        self.assertFalse(NoteTag.objects.exists())

    def test_every_kind_of_note_takes_tags(self):
        task_note = self.make(note_type="task", project_id=self.project.project_id, tags=["Plan"])
        channel = Channel.objects.create(
            team=self.team, kind=ChannelKind.GM, title="gm", owner=self.user
        )
        ChannelMember.objects.create(channel=channel, user=self.user, role="owner")
        chat_note = self.make(note_type="chat", chat_id=str(channel.id), tags=["Findings"])

        self.assertEqual(self.names(2, task_note["note_id"]), ["Plan"])
        self.assertEqual(self.names(3, chat_note["note_id"]), ["Findings"])
        self.assertTrue(TaskNoteMaster.objects.filter(note_id=task_note["note_id"]).exists())
        self.assertTrue(ChatNoteMaster.objects.filter(note_id=chat_note["note_id"]).exists())

    def test_a_bad_value_is_refused_and_no_note_is_made(self):
        for bad in ("Decision", [1], [""], ["x" * 41], [f"t{i}" for i in range(11)], {"a": 1}):
            text = self.refused(
                "create_note", note_type="personal", title="Nope", content_text="x", tags=bad
            )
            self.assertIn("tag", text.lower(), bad)
        self.assertFalse(PersonalNoteMaster.objects.exists())
        self.assertFalse(NoteTag.objects.exists())

    def test_an_empty_list_is_no_tags(self):
        made = self.make(tags=[])
        self.assertNotIn("tags", made)
        self.assertFalse(NoteTagLink.objects.exists())


class UpdateTests(Base):
    def test_tags_replace_and_empty_clears(self):
        made = self.make(tags=["Decision", "Plan"])
        note_id = made["note_id"]

        res = self.ok("update_note", note_type="personal", note_id=note_id, tags=["Findings"])
        self.assertEqual((res["tags"], res["changed_fields"]), (["Findings"], ["tags"]))
        self.assertEqual(self.names(1, note_id), ["Findings"])

        res = self.ok("update_note", note_type="personal", note_id=note_id, tags=[])
        self.assertEqual(self.names(1, note_id), [])
        self.assertEqual(res["changed_fields"], ["tags"])

    def test_an_unknown_name_on_update_changes_nothing(self):
        made = self.make(tags=["Decision"])
        text = self.refused(
            "update_note",
            note_type="personal",
            note_id=made["note_id"],
            title="Renamed",
            tags=["Decision", "Retro"],
        )
        self.assertIn("'Retro'", text)
        self.assertEqual(self.names(1, made["note_id"]), ["Decision"])
        self.assertEqual(
            PersonalNoteMaster.objects.get(note_id=made["note_id"]).title, "Decision: use Postgres"
        )
        self.assertFalse(NoteTag.objects.filter(name="Retro").exists())

    def test_leaving_tags_out_keeps_them(self):
        made = self.make(tags=["Decision"])
        self.ok("update_note", note_type="personal", note_id=made["note_id"], title="Renamed")
        self.assertEqual(self.names(1, made["note_id"]), ["Decision"])

    def test_the_same_tags_again_change_nothing(self):
        made = self.make(tags=["Decision"])
        res = self.ok(
            "update_note", note_type="personal", note_id=made["note_id"], tags=["decision"]
        )
        self.assertEqual(res["changed_fields"], [])

    def test_a_title_and_tags_in_one_call(self):
        made = self.make()
        res = self.ok(
            "update_note",
            note_type="personal",
            note_id=made["note_id"],
            title="Decision: use MySQL",
            tags=["Decision"],
        )
        self.assertEqual(res["changed_fields"], ["title", "tags"])
        self.assertEqual(self.names(1, made["note_id"]), ["Decision"])

    def test_with_nothing_to_change_it_still_says_what_to_pass(self):
        made = self.make()
        text = self.refused("update_note", note_type="personal", note_id=made["note_id"])
        self.assertIn("tags", text)

    def test_a_bad_value_changes_nothing(self):
        made = self.make(tags=["Decision"])
        self.refused(
            "update_note", note_type="personal", note_id=made["note_id"], title="X", tags="Plan"
        )
        self.assertEqual(self.names(1, made["note_id"]), ["Decision"])
        self.assertEqual(
            PersonalNoteMaster.objects.get(note_id=made["note_id"]).title, "Decision: use Postgres"
        )

    def test_a_viewer_cannot_change_tags_and_an_editor_can(self):
        note = self.other_users_note(role=3)
        text = self.refused(
            "update_note", note_type="personal", note_id=note.note_id, tags=["Plan"]
        )
        self.assertIn("Not authorized", text)
        self.assertFalse(NoteTagLink.objects.exists())

        NotePermissionMaster.objects.filter(user=self.user, note_id=note.note_id).update(role_id=2)
        self.ok("update_note", note_type="personal", note_id=note.note_id, tags=["Plan"])
        self.assertEqual(self.names(1, note.note_id), ["Plan"])

    def test_a_note_in_an_archived_project_refuses(self):
        made = self.make(note_type="task", project_id=self.project.project_id, tags=["Plan"])
        ProjectMaster.objects.filter(project_id=self.project.project_id).update(
            archived_at=timezone.now()
        )
        self.refused("update_note", note_type="task", note_id=made["note_id"], tags=[])
        self.assertEqual(self.names(2, made["note_id"]), ["Plan"])


class ReadTests(Base):
    def test_get_note_carries_the_tags_by_name(self):
        made = self.make(tags=["Plan", "Decision"])
        got = self.ok("get_note", note_type="personal", note_id=made["note_id"])
        self.assertEqual(got["tags"], ["Decision", "Plan"])

    def test_an_untagged_note_says_so(self):
        made = self.make()
        got = self.ok("get_note", note_type="personal", note_id=made["note_id"])
        self.assertEqual(got["tags"], [])

    def test_a_note_the_caller_cannot_read_gives_no_tags(self):
        note = PersonalNoteMaster.objects.create(team=self.team, owner=self.user2, title="Private")
        NotePermissionMaster.objects.create(
            team=self.team, user=self.user2, note_id=note.note_id, note_type=1, role_id=1
        )
        tag = NoteTag.objects.create(team=self.team, name="Secret", created_by=self.user2)
        NoteTagLink.objects.create(tag=tag, note_type=1, note_id=note.note_id)

        text = self.refused("get_note", note_type="personal", note_id=note.note_id)
        self.assertNotIn("Secret", text)


class PublishedSchemaTests(Base):
    def schema(self, name):
        tool = next(t for t in tools.CATALOG if t.name == name)
        return tools.input_schema(tool)["properties"]

    def test_both_tools_publish_tags_as_a_list_of_names(self):
        for name in ("create_note", "update_note"):
            tags = self.schema(name)["tags"]
            self.assertEqual((tags["type"], tags["items"]), ("array", {"type": "string"}))

    def test_the_in_app_declarations_have_no_tags(self):
        for name in ("create_note", "update_note"):
            self.assertNotIn("tags", REGISTRY[name].parameters_schema["properties"])
            (declaration,) = [d for d in _build_tool_declarations() if d.name == name]
            self.assertNotIn("tags", json.dumps(declaration.parameters_schema))

    def test_the_in_app_agent_ignores_the_argument(self):
        from origin.search_engine.agent.tools.base import ToolContext

        ctx = ToolContext(team_id=str(self.team.team_id), user_id=str(self.user.id))
        out = REGISTRY["create_note"].run(
            {"note_type": "personal", "title": "In app", "tags": ["Decision"]}, ctx
        )
        self.assertNotIn("tags", out)
        self.assertFalse(NoteTagLink.objects.exists())
