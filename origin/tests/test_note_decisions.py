"""The Decisions list (MIP-4234): the `decision` / `replaces` arguments of `create_note` and
`update_note` over MCP, and `GET /api/v2/note/decisions/`.
"""

from __future__ import annotations

import json
from unittest import mock

from django.db import connection
from django.test.utils import CaptureQueriesContext

from origin.models.common.team_models import TeamMaster, TeamMembers
from origin.models.note.common_note_models import NotePermissionMaster, NoteTag, NoteTagLink
from origin.models.note.decision_models import NoteDecision
from origin.models.note.personal_note_models import PersonalNoteMaster
from origin.models.note.task_note_models import TaskNoteMaster
from origin.models.project.prj_models import ProjectMaster, ProjectMembers
from origin.search_engine.agent.controller import _build_tool_declarations
from origin.search_engine.agent.tools import REGISTRY
from origin.services import note_decisions, note_tags
from origin.tests.test_mcp_note_tags import Base

URL = "/api/v2/note/decisions/"


class WriteTests(Base):
    def row(self, made):
        code = {"personal": 1, "task": 2}[made["note_type"]]
        return NoteDecision.objects.get(note_type=code, note_id=made["note_id"])

    def test_who_and_why_are_recorded_and_the_note_is_tagged(self):
        made = self.make(decision={"decided_by": "user", "why": "  One database\n to run. "})
        row = self.row(made)
        self.assertEqual(row.decided_by_kind, "person")
        self.assertEqual(row.decided_by_id, self.user.id)
        self.assertEqual(row.why, "One database to run.")
        self.assertEqual(made["tags"], ["Decision"])
        self.assertEqual(made["decision"], {"decided_by": str(self.user.id)})

    def test_the_ai_and_a_teammate_can_be_who_decided(self):
        ai = self.row(self.make(decision={"decided_by": "ai"}))
        self.assertEqual((ai.decided_by_kind, ai.decided_by_id), ("ai", None))
        mate = self.row(self.make(decision={"decided_by": str(self.user2.id)}))
        self.assertEqual((mate.decided_by_kind, mate.decided_by_id), ("person", self.user2.id))

    def test_the_ai_app_is_kept_when_the_connection_is_a_known_one(self):
        with mock.patch(
            "origin.services.inbox_via.connected_app_via",
            return_value={"kind": "oauth", "app": "claude"},
        ):
            row = self.row(self.make(decision={"decided_by": "ai"}))
        self.assertEqual(row.ai_app, "claude")

    def test_nothing_is_guessed(self):
        made = self.make(tags=["Decision"])
        self.assertNotIn("decision", made)
        self.assertFalse(NoteDecision.objects.exists())
        row = self.row(self.make(decision={"why": "Cheaper."}))
        self.assertEqual((row.decided_by_kind, row.decided_by_id), ("", None))

    def test_other_tags_are_kept_beside_decision(self):
        made = self.make(tags=["Plan"], decision={"decided_by": "user"})
        self.assertEqual(self.names(1, made["note_id"]), ["Decision", "Plan"])

    def test_a_renamed_decision_tag_is_the_one_added(self):
        note_tags.ensure_default_tags(self.team.team_id)
        NoteTag.objects.filter(team=self.team, default_key="decision").update(name="決定")
        made = self.make(decision={"decided_by": "user"})
        self.assertEqual(self.names(1, made["note_id"]), ["決定"])

    def test_bad_values_make_no_note(self):
        stranger = TeamMaster.objects.create(
            team_name="Other", team_email="o@example.com", owner=self.user2
        )
        outsider = self.user2.__class__.objects.create_user(
            username="outsider", email="x@example.com", password="x-pass-123"
        )
        TeamMembers.objects.create(team=stranger, attendee=outsider)
        for decision in (
            {"decided_by": str(outsider.id)},
            {"decided_by": "Mika"},
            {"decided_by": 3},
            {"why": "x" * 301},
            {"who": "user"},
            "user",
        ):
            self.refused("create_note", note_type="personal", title="Nope", decision=decision)
        self.assertFalse(PersonalNoteMaster.objects.exists())
        self.assertFalse(NoteDecision.objects.exists())

    def test_a_chat_note_is_not_a_decision_row(self):
        text = self.refused("create_note", note_type="chat", title="x", decision={"why": "y"})
        self.assertIn("chat notes", text)

    def test_replaces_links_by_url_or_id(self):
        old = self.make()
        new = self.make(
            replaces={"note_id": f"https://genosai.dev/workspace/notes/my/{old['note_id']}"}
        )
        self.assertEqual(
            new["decision"]["replaces"],
            {"note_id": old["note_id"], "note_type": "personal", "in_part": False},
        )
        part = self.make(
            replaces={"note_id": str(old["note_id"]), "note_type": "team", "in_part": True}
        )
        self.assertTrue(self.row(part).replaces_in_part)
        self.assertEqual(self.names(1, part["note_id"]), ["Decision"])

    def test_a_note_the_caller_cannot_read_answers_like_a_missing_one(self):
        hidden = PersonalNoteMaster.objects.create(team=self.team, owner=self.user2, title="Theirs")
        theirs = self.refused(
            "create_note",
            note_type="personal",
            title="x",
            replaces={"note_id": str(hidden.note_id), "note_type": "personal"},
        )
        missing = self.refused(
            "create_note",
            note_type="personal",
            title="x",
            replaces={"note_id": "987654", "note_type": "personal"},
        )
        self.assertEqual(theirs.replace(str(hidden.note_id), "N"), missing.replace("987654", "N"))
        self.assertEqual(PersonalNoteMaster.objects.count(), 1)

    def test_a_note_cannot_replace_itself(self):
        made = self.make()
        self.refused(
            "update_note",
            note_id=str(made["note_id"]),
            note_type="personal",
            replaces={"note_id": str(made["note_id"]), "note_type": "personal"},
        )

    def test_two_notes_cannot_replace_each_other(self):
        old = self.make()
        new = self.make(replaces={"note_id": str(old["note_id"]), "note_type": "personal"})
        self.refused(
            "update_note",
            note_id=str(old["note_id"]),
            note_type="personal",
            replaces={"note_id": str(new["note_id"]), "note_type": "personal"},
        )
        backwards = NoteDecision.objects.filter(note_id=old["note_id"], replaces_id__isnull=False)
        self.assertFalse(backwards.exists())

    def test_update_writes_only_what_is_given(self):
        old = self.make()
        made = self.make(tags=["Plan"])
        args = {"note_id": str(made["note_id"]), "note_type": "personal"}
        changed = self.ok("update_note", **args, decision={"decided_by": "user", "why": "First."})
        self.assertEqual(changed["changed_fields"], ["tags", "decision"])
        self.assertEqual(self.names(1, made["note_id"]), ["Decision", "Plan"])
        self.ok(
            "update_note",
            **args,
            replaces={"note_id": str(old["note_id"]), "note_type": "personal"},
        )
        self.ok("update_note", **args, decision={"decided_by": "ai"})
        row = self.row(made)
        self.assertEqual(
            (row.decided_by_kind, row.why, row.replaces_id), ("ai", "First.", old["note_id"])
        )
        self.ok("update_note", **args, decision={"decided_by": "", "why": ""}, replaces={})
        row.refresh_from_db()
        self.assertEqual((row.decided_by_kind, row.why, row.replaces_id), ("", "", None))

    def test_update_with_a_title_and_a_decision(self):
        made = self.make()
        changed = self.ok(
            "update_note",
            note_id=str(made["note_id"]),
            note_type="personal",
            title="Decision: use SQLite",
            decision={"decided_by": "user"},
        )
        self.assertIn("decision", changed["changed_fields"])
        self.assertEqual(changed["decision"], {"decided_by": str(self.user.id)})

    def test_a_reader_cannot_record_a_decision(self):
        note = self.other_users_note(role=3)
        self.refused(
            "update_note",
            note_id=str(note.note_id),
            note_type="personal",
            decision={"decided_by": "user"},
        )
        self.assertFalse(NoteDecision.objects.exists())
        self.assertFalse(NoteTagLink.objects.exists())

    def test_the_row_dies_with_the_note(self):
        made = self.make(decision={"why": "x"})
        PersonalNoteMaster.objects.filter(note_id=made["note_id"]).delete()
        self.assertFalse(NoteDecision.objects.exists())

    def test_the_in_app_model_is_not_offered_the_arguments(self):
        for name in ("create_note", "update_note"):
            (declaration,) = [d for d in _build_tool_declarations() if d.name == name]
            for argument in ("decision", "replaces"):
                self.assertNotIn(argument, REGISTRY[name].parameters_schema["properties"])
                self.assertNotIn(argument, declaration.parameters_schema["properties"])


class ListTests(Base):
    def setUp(self):
        super().setUp()
        note_tags.ensure_default_tags(self.team.team_id)
        self.tag = NoteTag.objects.get(team=self.team, default_key="decision")

    def personal(self, title, *, owner=None, tagged=True, team=None, **facts):
        owner = owner or self.user
        note = PersonalNoteMaster.objects.create(team=team or self.team, owner=owner, title=title)
        NotePermissionMaster.objects.create(
            team=self.team, user=owner, note_id=note.note_id, note_type=1, role_id=1
        )
        self._mark(1, note.note_id, tagged, facts)
        return note

    def task_note(self, title, *, project=None, tagged=True, **facts):
        note = TaskNoteMaster.objects.create(
            team=self.team,
            project=project or self.project,
            task=None if project else self.task,
            owner=self.user,
            title=title,
        )
        self._mark(2, note.note_id, tagged, facts)
        return note

    def _mark(self, code, note_id, tagged, facts):
        if tagged:
            NoteTagLink.objects.create(tag=self.tag, note_type=code, note_id=note_id)
        if facts:
            NoteDecision.objects.create(note_type=code, note_id=note_id, **facts)

    def person(self, **facts):
        return {"decided_by_kind": "person", "decided_by": self.user, **facts}

    def read(self, user=None, **params):
        self.authenticate(user)
        res = self.client.get(URL, {"team_id": str(self.team.team_id), **params})
        self.assertEqual(res.status_code, 200, res.data)
        return json.loads(res.content)

    def titles(self, **params):
        return [i["title"] for i in self.read(**params)["items"]]

    def test_the_first_view_is_what_people_decided(self):
        self.personal("Decision: by me", **self.person(why="Because."))
        self.personal("Decision: by the AI", decided_by_kind="ai", ai_app="claude")
        self.personal("Decision: unmarked")
        self.personal("A note", tagged=False)
        page = self.read()
        self.assertEqual(page["view"], "people")
        self.assertEqual(page["counts"], {"people": 1, "ai": 1, "all": 3})
        self.assertEqual((page["total"], page["peopleTotal"]), (3, 1))
        item = page["items"][0]
        self.assertEqual((item["title"], item["why"]), ("by me", "Because."))
        self.assertEqual(item["decidedBy"]["name"], "testuser")
        self.assertEqual(self.titles(view="ai"), ["by the AI"])
        self.assertEqual(
            self.read(view="ai")["items"][0]["decidedBy"], {"kind": "ai", "app": "claude"}
        )
        everything = self.read(view="all")["items"]
        self.assertEqual([i["title"] for i in everything], ["unmarked", "by the AI", "by me"])
        self.assertIsNone(everything[0]["decidedBy"])

    def test_the_first_view_is_everything_while_nobody_is_named(self):
        self.personal("Decision: unmarked")
        page = self.read()
        self.assertEqual(page["view"], "all")
        self.assertEqual(len(page["items"]), 1)

    def test_a_task_note_carries_its_project_and_task(self):
        self.task_note("Decision: on a task", **self.person())
        item = self.read()["items"][0]
        self.assertEqual(item["projectName"], "Website Redesign")
        self.assertEqual((item["taskKey"], item["taskId"]), ("WRD-7", self.task.task_id))
        self.assertEqual(
            self.read()["projects"],
            [{"projectId": self.project.project_id, "projectName": "Website Redesign"}],
        )

    def test_only_what_the_person_may_open(self):
        self.personal("Decision: theirs, private", owner=self.user2)
        shared = self.personal("Decision: theirs, shared", owner=self.user2)
        NotePermissionMaster.objects.create(
            team=self.team, user=self.user, note_id=shared.note_id, note_type=1, role_id=3
        )
        hidden = ProjectMaster.objects.create(
            team=self.team,
            project_name="Secret",
            code="SEC",
            owner=self.user2,
            project_system_user=self.user2,
        )
        ProjectMembers.objects.create(team=self.team, project=hidden, attendee=self.user2)
        self.task_note("Decision: secret project", project=hidden)
        self.assertEqual(self.titles(), ["theirs, shared"])
        self.assertEqual(
            sorted(self.titles(user=self.user2)),
            ["secret project", "theirs, private", "theirs, shared"],
        )

    def test_a_note_shared_from_outside_its_project_names_no_project(self):
        note = self.task_note("Decision: lent")
        NotePermissionMaster.objects.create(
            team=self.team, user=self.user2, note_id=note.note_id, note_type=2, role_id=3
        )
        page = self.read(user=self.user2)
        item = page["items"][0]
        self.assertEqual((item["projectName"], item["taskKey"]), (None, None))
        self.assertEqual(page["projects"], [])

    def test_another_team_and_a_stranger(self):
        other = TeamMaster.objects.create(
            team_name="Other", team_email="o@example.com", owner=self.user
        )
        TeamMembers.objects.create(team=other, attendee=self.user)
        self.personal("Decision: elsewhere", team=other)
        self.assertEqual(self.titles(), [])
        outsider = self.user.__class__.objects.create_user(
            username="outsider", email="x@example.com", password="x-pass-123"
        )
        self.authenticate(outsider)
        res = self.client.get(URL, {"team_id": str(self.team.team_id)})
        self.assertEqual(res.status_code, 403)
        self.unauthenticate()
        self.assertEqual(self.client.get(URL, {"team_id": str(self.team.team_id)}).status_code, 401)

    def test_a_bad_team_id_is_a_400(self):
        self.authenticate()
        self.assertEqual(self.client.get(URL, {"team_id": "nope"}).status_code, 400)

    def test_search_reads_the_title_and_the_why_and_the_counts_follow(self):
        self.personal("Decision: use Postgres", **self.person(why="One database."))
        self.personal("Decision: ship in May", decided_by_kind="ai", why="The shop opens.")
        self.assertEqual(self.titles(q="POSTGRES", view="all"), ["use Postgres"])
        self.assertEqual(self.titles(q="shop opens", view="all"), ["ship in May"])
        self.assertEqual(self.read(q="database")["counts"], {"people": 1, "ai": 0, "all": 1})
        # "Decision:" is not part of the title.
        self.assertEqual(self.titles(q="decision", view="all"), [])

    def test_the_project_filter(self):
        self.task_note("Decision: on a task")
        self.personal("Decision: mine")
        self.assertEqual(self.titles(project_id=self.project.project_id), ["on a task"])

    def test_pages(self):
        for n in range(5):
            self.personal(f"Decision: {n}")
        first = self.read(limit=2)
        self.assertEqual([i["title"] for i in first["items"]], ["4", "3"])
        self.assertEqual(first["nextOffset"], 2)
        last = self.read(limit=2, offset=4)
        self.assertEqual([i["title"] for i in last["items"]], ["0"])
        self.assertIsNone(last["nextOffset"])

    def test_replaced_by_shows_only_to_who_can_open_the_newer_one(self):
        old = self.personal("Decision: 24 hours", owner=self.user2)
        NotePermissionMaster.objects.create(
            team=self.team, user=self.user, note_id=old.note_id, note_type=1, role_id=3
        )
        new = self.personal("Decision: 2 hours", replaces_type=1, replaces_id=old.note_id)
        mine = {i["title"]: i["replacedBy"] for i in self.read()["items"]}
        self.assertEqual(mine["24 hours"]["noteId"], new.note_id)
        self.assertEqual(mine["24 hours"]["title"], "2 hours")
        self.assertFalse(mine["24 hours"]["inPart"])
        theirs = self.read(user=self.user2)["items"]
        self.assertEqual([(i["title"], i["replacedBy"]) for i in theirs], [("24 hours", None)])

    def test_a_full_replacement_wins_over_a_partial_one(self):
        old = self.personal("Decision: old")
        full = self.personal("Decision: full", replaces_type=1, replaces_id=old.note_id)
        self.personal(
            "Decision: part", replaces_type=1, replaces_id=old.note_id, replaces_in_part=True
        )
        items = {i["title"]: i for i in self.read()["items"]}
        self.assertEqual(items["old"]["replacedBy"]["noteId"], full.note_id)

    def test_the_number_of_queries_does_not_grow_with_the_list(self):
        def measure():
            self.authenticate()
            with CaptureQueriesContext(connection) as ctx:
                note_decisions.list_decisions(team_id=self.team.team_id, user_id=self.user.id)
            return len(ctx.captured_queries)

        def add(n):
            old = self.task_note(f"Decision: old {n}", **self.person())
            self.task_note(
                f"Decision: new {n}", replaces_type=2, replaces_id=old.note_id, **self.person()
            )
            self.personal(f"Decision: mine {n}", **self.person())
            theirs = self.personal(f"Decision: shared {n}", owner=self.user2, **self.person())
            NotePermissionMaster.objects.create(
                team=self.team, user=self.user, note_id=theirs.note_id, note_type=1, role_id=3
            )

        add(0)
        few = measure()
        for n in range(1, 8):
            add(n)
        self.assertEqual(measure(), few)
        self.assertLessEqual(few, 14)
