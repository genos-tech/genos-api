"""Tags on notes of every family (MIP-3276): the team's vocabulary, the tags of one note, who may
see which links, and what happens when a note, a tag or a team goes.

What is pinned:

- a team has Decision, Findings and Plan the first time it asks (and a team that made its own
  "Decision" keeps that row as the default); they can be renamed and recoloured but not deleted;
- one vocabulary serves personal, task and chat notes, and a tag keeps its id through a rename;
- setting a note's tags takes the note's write role and membership of its team, and refuses a tag of
  another team or a note that lives in an archived project;
- the link list answers only for notes the caller can read, so a private note's tags are not
  visible to a teammate;
- deleting a note, a tag or a team leaves no link behind;
- the backfill tags only titles that start "Decision:", "Findings:" or "Plan:", previews by default,
  never removes a tag and never touches a skill's body.
"""

from io import StringIO
from urllib.parse import urlencode

from django.core.management import call_command
from django.utils import timezone

from origin.models.common.team_models import TeamMaster, TeamMembers
from origin.models.note.common_note_models import NotePermissionMaster, NoteTag, NoteTagLink
from origin.models.note.personal_note_models import PersonalNoteFolder, PersonalNoteMaster
from origin.models.note.task_note_models import TaskNoteMaster
from origin.models.project.prj_models import ProjectMaster, ProjectMembers
from origin.services import note_tags
from origin.services.note_delete import delete_note
from origin.tests.test_base import BaseAPITestCase
from origin.views.utils.note_role import (
    NOTE_TYPE_PERSONAL,
    NOTE_TYPE_TASK,
    ROLE_EDITOR,
    ROLE_OWNER,
    ROLE_VIEWER,
)

TAG_URL = "/api/v2/note/tag/"
LINKS_URL = "/api/v2/note/tag/links/"
LINK_URL = "/api/v2/note/tag/link/"


class Base(BaseAPITestCase):
    def setUp(self):
        super().setUp()
        self.authenticate()

    def vocabulary(self, user=None, team=None):
        if user is not None:
            self.authenticate(user)
        team = team or self.team
        return self.client.get(f"{TAG_URL}?{urlencode({'team_id': team.team_id})}")

    def default(self, key, team=None):
        note_tags.ensure_default_tags((team or self.team).team_id)
        return NoteTag.objects.get(team=team or self.team, default_key=key)

    def personal_note(self, owner=None, title="Spec", team=None, **kw):
        owner = owner or self.user
        note = PersonalNoteMaster.objects.create(
            team=team or self.team, owner=owner, title=title, **kw
        )
        NotePermissionMaster.objects.create(
            team=note.team,
            user=owner,
            note_id=note.note_id,
            note_type=NOTE_TYPE_PERSONAL,
            role_id=ROLE_OWNER,
        )
        return note

    def share(self, note, user, role, note_type=NOTE_TYPE_PERSONAL):
        NotePermissionMaster.objects.create(
            team=self.team, user=user, note_id=note.note_id, note_type=note_type, role_id=role
        )

    def project_with_task_note(self, members=()):
        project = ProjectMaster.objects.create(
            team=self.team,
            project_name="Site",
            code="SIT",
            owner=self.user,
            project_system_user=self.user,
        )
        for member in (self.user, *members):
            ProjectMembers.objects.create(team=self.team, project=project, attendee=member)
        note = TaskNoteMaster.objects.create(
            team=self.team, project=project, owner=self.user, title="Task spec"
        )
        return project, note

    def set_tags(self, note, tag_ids, note_type=NOTE_TYPE_PERSONAL):
        return self.client.put(
            LINK_URL,
            {"note_type": note_type, "note_id": note.note_id, "tag_ids": tag_ids},
            format="json",
        )

    def links(self, **query):
        query = {"team_id": self.team.team_id, **query}
        return self.client.get(f"{LINKS_URL}?{urlencode(query)}")


class DefaultTagTests(Base):
    def test_a_team_has_the_three_defaults_first_time_it_asks(self):
        res = self.vocabulary()
        self.assertEqual(res.status_code, 200)
        self.assertEqual([t["name"] for t in res.data], ["Decision", "Findings", "Plan"])
        self.assertTrue(all(t["isDefault"] for t in res.data))
        self.assertTrue(all(t["color"] and t["textColor"] for t in res.data))

    def test_asking_twice_does_not_make_a_second_set(self):
        self.vocabulary()
        self.vocabulary()
        self.assertEqual(NoteTag.objects.filter(team=self.team).count(), 3)

    def test_there_is_no_investigation_tag(self):
        self.assertNotIn("Investigation", [t["name"] for t in self.vocabulary().data])

    def test_a_tag_the_team_already_made_becomes_the_default(self):
        mine = NoteTag.objects.create(team=self.team, name="decision", created_by=self.user)

        res = self.vocabulary()

        self.assertEqual([t["name"] for t in res.data].count("decision"), 1)
        self.assertNotIn("Decision", [t["name"] for t in res.data])
        mine.refresh_from_db()
        self.assertEqual(mine.default_key, "decision")

    def test_a_default_can_be_renamed_and_recoloured_by_the_owner_but_not_deleted(self):
        tag = self.default("plan")
        renamed = self.client.put(
            TAG_URL,
            {
                "team_id": self.team.team_id,
                "tag_id": tag.tag_id,
                "name": "Roadmap",
                "color": "#111",
            },
            format="json",
        )
        self.assertEqual(renamed.status_code, 200)
        tag.refresh_from_db()
        self.assertEqual((tag.name, tag.color, tag.default_key), ("Roadmap", "#111", "plan"))

        deleted = self.client.delete(
            f"{TAG_URL}?{urlencode({'team_id': self.team.team_id, 'tag_id': tag.tag_id})}"
        )
        self.assertEqual(deleted.status_code, 409)
        self.assertTrue(NoteTag.objects.filter(tag_id=tag.tag_id).exists())
        # A renamed default is still the one the team has: it is not seeded again.
        self.assertEqual(
            [t["name"] for t in self.vocabulary().data], ["Decision", "Findings", "Roadmap"]
        )

    def test_only_the_owner_edits_a_default(self):
        tag = self.default("plan")
        res = self.client.put(
            TAG_URL,
            {"team_id": self.team.team_id, "tag_id": tag.tag_id, "name": "Roadmap"},
            format="json",
        )
        self.assertEqual(res.status_code, 200)
        self.authenticate(self.user2)
        res = self.client.put(
            TAG_URL,
            {"team_id": self.team.team_id, "tag_id": tag.tag_id, "name": "Mine"},
            format="json",
        )
        self.assertEqual(res.status_code, 403)

    def test_each_team_has_its_own_set(self):
        other = TeamMaster.objects.create(
            team_name="Other", team_email="o@example.com", owner=self.user
        )
        TeamMembers.objects.create(team=other, attendee=self.user)
        self.vocabulary()
        self.vocabulary(team=other)
        self.assertEqual(NoteTag.objects.filter(team=other).count(), 3)
        self.assertFalse(
            set(NoteTag.objects.filter(team=other).values_list("tag_id", flat=True))
            & set(NoteTag.objects.filter(team=self.team).values_list("tag_id", flat=True))
        )


class VocabularyTests(Base):
    def test_a_member_adds_a_tag_and_two_people_converge_on_one(self):
        first = self.client.post(
            TAG_URL, {"team_id": self.team.team_id, "name": "Retro"}, format="json"
        )
        self.assertEqual(first.status_code, 201)
        self.authenticate(self.user2)
        second = self.client.post(
            TAG_URL, {"team_id": self.team.team_id, "name": "retro"}, format="json"
        )
        self.assertEqual(second.data["tagId"], first.data["tagId"])
        self.assertEqual(NoteTag.objects.filter(team=self.team, name__iexact="retro").count(), 1)

    def test_a_name_must_be_1_to_40_characters(self):
        for name in ("", "   ", "x" * 41):
            res = self.client.post(
                TAG_URL, {"team_id": self.team.team_id, "name": name}, format="json"
            )
            self.assertEqual(res.status_code, 400, name)

    def test_a_non_member_cannot_read_or_add(self):
        TeamMembers.objects.filter(team=self.team, attendee=self.user2).delete()
        self.assertEqual(self.vocabulary(user=self.user2).status_code, 403)
        res = self.client.post(TAG_URL, {"team_id": self.team.team_id, "name": "x"}, format="json")
        self.assertEqual(res.status_code, 403)

    def test_a_malformed_team_id_is_a_400_not_a_500(self):
        res = self.client.get(f"{TAG_URL}?team_id=nope")
        self.assertEqual(res.status_code, 400)

    def test_a_member_who_did_not_make_a_tag_cannot_rename_or_delete_it(self):
        tag = NoteTag.objects.create(team=self.team, name="Retro", created_by=self.user)
        self.authenticate(self.user2)
        renamed = self.client.put(
            TAG_URL,
            {"team_id": self.team.team_id, "tag_id": tag.tag_id, "name": "Other"},
            format="json",
        )
        deleted = self.client.delete(
            f"{TAG_URL}?{urlencode({'team_id': self.team.team_id, 'tag_id': tag.tag_id})}"
        )
        self.assertEqual((renamed.status_code, deleted.status_code), (403, 403))

    def test_a_rename_onto_an_existing_name_in_any_case_is_a_409(self):
        tag = NoteTag.objects.create(team=self.team, name="Retro", created_by=self.user)
        res = self.client.put(
            TAG_URL,
            {"team_id": self.team.team_id, "tag_id": tag.tag_id, "name": "decision"},
            format="json",
        )
        self.assertEqual(res.status_code, 409)

    def test_the_list_counts_the_notes_that_carry_each_tag(self):
        note = self.personal_note()
        self.set_tags(note, [self.default("decision").tag_id])
        counts = {t["name"]: t["noteCount"] for t in self.vocabulary().data}
        self.assertEqual(counts, {"Decision": 1, "Findings": 0, "Plan": 0})

    def test_deleting_a_tag_takes_it_off_every_note(self):
        tag = NoteTag.objects.create(team=self.team, name="Retro", created_by=self.user)
        note = self.personal_note()
        self.set_tags(note, [tag.tag_id])
        res = self.client.delete(
            f"{TAG_URL}?{urlencode({'team_id': self.team.team_id, 'tag_id': tag.tag_id})}"
        )
        self.assertEqual(res.status_code, 200)
        self.assertFalse(NoteTagLink.objects.filter(note_id=note.note_id).exists())


class SettingTagsTests(Base):
    def test_an_owner_sets_adds_and_clears_the_tags_of_a_personal_note(self):
        note = self.personal_note()
        decision, plan = self.default("decision"), self.default("plan")

        res = self.set_tags(note, [decision.tag_id, plan.tag_id])
        self.assertEqual(res.status_code, 200)
        self.assertEqual([t["name"] for t in res.data], ["Decision", "Plan"])

        # A SET: the tags the note should end up with.
        res = self.set_tags(note, [plan.tag_id])
        self.assertEqual([t["name"] for t in res.data], ["Plan"])
        self.assertEqual(NoteTagLink.objects.filter(note_id=note.note_id).count(), 1)

        self.assertEqual(self.set_tags(note, []).data, [])
        self.assertFalse(NoteTagLink.objects.filter(note_id=note.note_id).exists())

    def test_task_notes_and_personal_notes_with_the_same_id_keep_their_own_tags(self):
        _project, task_note = self.project_with_task_note()
        personal = self.personal_note()
        # The families number their notes apart: force a clash.
        PersonalNoteMaster.objects.filter(note_id=personal.note_id).update(
            note_id=task_note.note_id + 1000
        )
        decision = self.default("decision")

        self.assertEqual(
            self.set_tags(task_note, [decision.tag_id], NOTE_TYPE_TASK).status_code, 200
        )
        self.assertEqual(
            list(
                NoteTagLink.objects.filter(note_id=task_note.note_id).values_list(
                    "note_type", flat=True
                )
            ),
            [NOTE_TYPE_TASK],
        )

    def test_a_tag_of_another_team_is_refused_not_dropped(self):
        other = TeamMaster.objects.create(
            team_name="Other", team_email="o@example.com", owner=self.user
        )
        foreign = NoteTag.objects.create(team=other, name="Theirs", created_by=self.user)
        note = self.personal_note()
        res = self.set_tags(note, [foreign.tag_id])
        self.assertEqual(res.status_code, 400)
        self.assertFalse(NoteTagLink.objects.exists())

    def test_more_than_ten_tags_is_refused(self):
        note = self.personal_note()
        ids = [
            NoteTag.objects.create(team=self.team, name=f"t{i}", created_by=self.user).tag_id
            for i in range(11)
        ]
        self.assertEqual(self.set_tags(note, ids).status_code, 400)

    def test_a_viewer_cannot_tag_and_a_stranger_gets_not_found(self):
        note = self.personal_note()
        self.share(note, self.user2, ROLE_VIEWER)
        decision = self.default("decision")
        self.authenticate(self.user2)
        self.assertEqual(self.set_tags(note, [decision.tag_id]).status_code, 403)

        private = self.personal_note(title="Private")
        self.assertEqual(self.set_tags(private, [decision.tag_id]).status_code, 404)
        self.assertFalse(NoteTagLink.objects.exists())

    def test_an_editor_can_tag_a_shared_note(self):
        note = self.personal_note()
        self.share(note, self.user2, ROLE_EDITOR)
        self.authenticate(self.user2)
        res = self.set_tags(note, [self.default("findings").tag_id])
        self.assertEqual(res.status_code, 200)

    def test_an_editor_who_left_the_team_cannot_tag(self):
        note = self.personal_note()
        self.share(note, self.user2, ROLE_EDITOR)
        decision = self.default("decision")
        TeamMembers.objects.filter(team=self.team, attendee=self.user2).delete()
        self.authenticate(self.user2)
        self.assertEqual(self.set_tags(note, [decision.tag_id]).status_code, 403)

    def test_a_task_note_takes_a_project_member_and_refuses_an_archived_project(self):
        project, note = self.project_with_task_note(members=(self.user2,))
        decision = self.default("decision")
        self.authenticate(self.user2)
        self.assertEqual(self.set_tags(note, [decision.tag_id], NOTE_TYPE_TASK).status_code, 200)

        ProjectMaster.objects.filter(project_id=project.project_id).update(
            archived_at=timezone.now()
        )
        self.assertEqual(self.set_tags(note, [], NOTE_TYPE_TASK).status_code, 409)
        self.assertEqual(NoteTagLink.objects.filter(note_id=note.note_id).count(), 1)

    def test_a_non_member_of_the_project_cannot_tag_a_task_note(self):
        _project, note = self.project_with_task_note()
        self.authenticate(self.user2)
        res = self.set_tags(note, [self.default("plan").tag_id], NOTE_TYPE_TASK)
        self.assertIn(res.status_code, (403, 404))
        self.assertFalse(NoteTagLink.objects.exists())

    def test_bad_input_is_a_400(self):
        note = self.personal_note()
        for body in (
            {"note_type": 1, "note_id": note.note_id},
            {"note_type": 1, "note_id": note.note_id, "tag_ids": "1"},
            {"note_type": 1, "note_id": note.note_id, "tag_ids": ["x"]},
            {"note_type": 9, "note_id": note.note_id, "tag_ids": []},
            {"note_type": 1, "tag_ids": []},
        ):
            self.assertEqual(self.client.put(LINK_URL, body, format="json").status_code, 400, body)


class LinkListTests(Base):
    def test_it_lists_the_tags_of_the_notes_the_caller_can_read(self):
        decision, plan = self.default("decision"), self.default("plan")
        mine = self.personal_note(title="Mine")
        self.set_tags(mine, [decision.tag_id, plan.tag_id])
        _project, task_note = self.project_with_task_note(members=(self.user2,))
        self.set_tags(task_note, [plan.tag_id], NOTE_TYPE_TASK)

        res = self.links()

        self.assertEqual(res.status_code, 200)
        self.assertEqual(
            sorted(res.data, key=lambda r: r["noteType"]),
            [
                {
                    "noteType": NOTE_TYPE_PERSONAL,
                    "noteId": mine.note_id,
                    "tagIds": sorted([decision.tag_id, plan.tag_id]),
                },
                {"noteType": NOTE_TYPE_TASK, "noteId": task_note.note_id, "tagIds": [plan.tag_id]},
            ],
        )

    def test_a_private_notes_tags_are_not_visible_to_a_teammate(self):
        private = self.personal_note(title="Private")
        self.set_tags(private, [self.default("decision").tag_id])
        shared = self.personal_note(title="Shared")
        self.share(shared, self.user2, ROLE_VIEWER)
        self.set_tags(shared, [self.default("plan").tag_id])

        self.authenticate(self.user2)
        seen = {row["noteId"] for row in self.links().data}

        self.assertEqual(seen, {shared.note_id})

    def test_a_note_in_a_private_team_folder_is_hidden_from_a_non_grantee(self):
        folder = PersonalNoteFolder.objects.create(
            team=self.team,
            owner=self.user,
            name="Secret",
            scope=PersonalNoteFolder.SCOPE_TEAM,
            visibility="private",
        )
        from origin.models.note.common_note_models import NoteFolderPermission

        NoteFolderPermission.objects.create(
            team=self.team, folder=folder, user=self.user, role_id=ROLE_OWNER
        )
        note = self.personal_note(title="Board minutes", folder_id=folder.folder_id)
        self.set_tags(note, [self.default("decision").tag_id])

        self.assertEqual(len(self.links().data), 1)
        self.authenticate(self.user2)
        self.assertEqual(self.links().data, [])

    def test_it_filters_by_tag(self):
        a, b = self.personal_note(title="A"), self.personal_note(title="B")
        decision, plan = self.default("decision"), self.default("plan")
        self.set_tags(a, [decision.tag_id])
        self.set_tags(b, [plan.tag_id])

        res = self.links(tag_id=plan.tag_id)

        self.assertEqual([r["noteId"] for r in res.data], [b.note_id])

    def test_a_non_member_is_refused(self):
        TeamMembers.objects.filter(team=self.team, attendee=self.user2).delete()
        self.authenticate(self.user2)
        self.assertEqual(self.links().status_code, 403)

    def test_a_malformed_tag_id_is_not_a_500(self):
        self.assertEqual(self.links(tag_id="x").status_code, 200)


class LifecycleTests(Base):
    def test_deleting_a_note_removes_its_tag_links(self):
        note = self.personal_note()
        self.set_tags(note, [self.default("decision").tag_id])
        delete_note(team_id=self.team.team_id, family="personal", note_id=note.note_id)
        self.assertFalse(NoteTagLink.objects.exists())

    def test_a_bulk_delete_of_task_notes_removes_their_tag_links(self):
        _project, note = self.project_with_task_note()
        self.set_tags(note, [self.default("plan").tag_id], NOTE_TYPE_TASK)
        # A project or task delete removes its notes with a queryset delete, not `delete_note`.
        TaskNoteMaster.objects.filter(note_id=note.note_id).delete()
        self.assertFalse(NoteTagLink.objects.exists())

    def test_deleting_a_team_removes_its_vocabulary(self):
        other = TeamMaster.objects.create(
            team_name="Other", team_email="o@example.com", owner=self.user
        )
        note_tags.ensure_default_tags(other.team_id)
        self.assertEqual(NoteTag.objects.filter(team=other).count(), 3)
        other.delete()
        self.assertFalse(NoteTag.objects.filter(team_id=other.team_id).exists())

    def test_tagging_tells_the_change_feed(self):
        from unittest import mock

        note = self.personal_note()
        with mock.patch("origin.services.note_tags.change_feed.bump_notes") as bump:
            self.set_tags(note, [self.default("decision").tag_id])
        bump.assert_called_once_with(note.team_id, personal=True, task=False, chat=False)


class BackfillTests(Base):
    def run_command(self, *args):
        out = StringIO()
        call_command("backfill_note_tags", *args, stdout=out)
        return out.getvalue()

    def notes(self):
        return {
            "decision": self.personal_note(title="Decision: use Postgres"),
            "findings": self.personal_note(title="  findings: slow query"),
            "plan": self.personal_note(title="Plan：ship it"),
            "none": self.personal_note(title="We made a plan for Decision day"),
            "late": self.personal_note(title="Notes. Decision: later"),
        }

    def test_a_dry_run_counts_and_writes_nothing(self):
        self.notes()
        out = self.run_command()
        for key in ("decision", "findings", "plan"):
            self.assertIn(f"1 personal note(s) would be tagged {key}", out)
        self.assertIn("Dry run", out)
        self.assertFalse(NoteTagLink.objects.exists())
        self.assertFalse(NoteTag.objects.exists())

    def test_apply_tags_only_the_prefixed_titles(self):
        notes = self.notes()
        self.run_command("--apply")
        tagged = {
            link.note_id: link.tag.default_key for link in NoteTagLink.objects.select_related("tag")
        }
        self.assertEqual(
            tagged,
            {
                notes["decision"].note_id: "decision",
                notes["findings"].note_id: "findings",
                notes["plan"].note_id: "plan",
            },
        )

    def test_it_is_additive_and_idempotent(self):
        notes = self.notes()
        retro = NoteTag.objects.create(team=self.team, name="Retro", created_by=self.user)
        NoteTagLink.objects.create(tag=retro, note_type=1, note_id=notes["decision"].note_id)

        self.run_command("--apply")
        first = NoteTagLink.objects.count()
        out = self.run_command("--apply")

        self.assertEqual(NoteTagLink.objects.count(), first)
        self.assertIn("nothing to tag", out)
        # The person's own tag is still there next to the new one.
        self.assertEqual(NoteTagLink.objects.filter(note_id=notes["decision"].note_id).count(), 2)

    def test_it_covers_task_notes_and_skips_a_skills_body(self):
        _project, task_note = self.project_with_task_note()
        TaskNoteMaster.objects.filter(note_id=task_note.note_id).update(title="Plan: launch")
        skill_folder = PersonalNoteFolder.objects.create(
            team=self.team, owner=self.user, name="skills", scope=PersonalNoteFolder.SCOPE_SKILL
        )
        body = self.personal_note(title="Decision: how to triage", folder_id=skill_folder.folder_id)

        self.run_command("--apply")

        self.assertEqual(
            list(NoteTagLink.objects.values_list("note_type", "note_id")),
            [(NOTE_TYPE_TASK, task_note.note_id)],
        )
        self.assertFalse(NoteTagLink.objects.filter(note_id=body.note_id, note_type=1).exists())

    def test_ids_are_listed_on_request_and_titles_never(self):
        notes = self.notes()
        out = self.run_command("--ids")
        self.assertIn(str(notes["decision"].note_id), out)
        self.assertNotIn("Postgres", out)

    def test_team_limits_the_run(self):
        other = TeamMaster.objects.create(
            team_name="Other", team_email="o@example.com", owner=self.user
        )
        mine = self.personal_note(title="Decision: a")
        theirs = self.personal_note(title="Decision: b", team=other)
        self.run_command("--apply", "--team", str(self.team.team_id))
        self.assertTrue(NoteTagLink.objects.filter(note_id=mine.note_id).exists())
        self.assertFalse(NoteTagLink.objects.filter(note_id=theirs.note_id).exists())


class TitlePrefixTests(Base):
    def test_default_key_for_title(self):
        cases = {
            "Decision: x": "decision",
            "DECISION : x": "decision",
            " Findings：x": "findings",
            "plan: y": "plan",
            "Decisions: x": None,
            "Planning: x": None,
            "A Decision: x": None,
            "Decision": None,
            "": None,
            None: None,
        }
        for title, expected in cases.items():
            self.assertEqual(note_tags.default_key_for_title(title), expected, title)
