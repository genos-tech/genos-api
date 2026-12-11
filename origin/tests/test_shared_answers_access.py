"""A collected "previous answer" follows the access of its sources.

The audience stored on a `spotlight_answer` chunk is the one the answer had when it was
collected, so the search view judges each hit again, by the collection rule itself
(`shared_answers.judge_run`), before it shows it (MIP-3074).

No LLM and no OpenSearch: the chunks are built by the real chunker into the in-memory index of
`test_shared_answers`, and `search` is replaced by a lookup that applies the stored audience, as
the query filter does.
"""

from unittest import mock

from rest_framework.test import APIClient

from origin.models.chat.unified_models import Channel, ChannelKind, ChannelMember
from origin.models.common.team_models import TeamMembers
from origin.models.note.common_note_models import NotePermissionMaster
from origin.models.note.personal_note_models import PersonalNoteFolder, PersonalNoteMaster
from origin.models.project.prj_models import ProjectMaster, ProjectMembers
from origin.models.task.milestone_models import MilestoneMaster
from origin.models.task.task_models import TaskMaster
from origin.search_engine import ingestion, shared_answers
from origin.search_engine import search as search_module
from origin.search_engine.agent import source_visibility
from origin.search_engine.agent.source_visibility import source_acl_user_ids
from origin.search_engine.chunkers.spotlight_answer_chunker import iter_spotlight_answer_chunks
from origin.search_engine.models import AgentRun, AgentStep

from .test_shared_answers import SharedAnswersTestCase

SEARCH_URL = "/api/v2/search/"


class AnswerAccessTestCase(SharedAnswersTestCase):
    def setUp(self):
        super().setUp()
        patcher = mock.patch("origin.search_engine.views.search", side_effect=self.fake_search)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.client2 = APIClient()
        self.client2.force_authenticate(user=self.user2)
        #: Rows the fake search returns beside the answers, whatever the audience.
        self.other_rows = []

    def fake_search(self, *, query, team_id, user_id, **kwargs):
        terms = set(search_module._viewer_acl_terms(team_id, user_id))
        return {
            "query": query,
            "results": [
                {"entity_type": d["entity_type"], "entity_id": d["entity_id"]}
                for d in self.index.docs.values()
                if d["entity_type"] == "spotlight_answer" and terms & set(d["acl_user_ids"])
            ]
            + list(self.other_rows),
        }

    def collect(self, tool_name, result_json, **kwargs):
        """A run that read one thing, indexed by the real lane builder."""
        run = self.make_run(self.make_session(), cites_task=False, index=False, **kwargs)
        AgentStep.objects.create(
            run=run, step_index=0, tool_name=tool_name, result_json=result_json
        )
        self.index_pass()
        return run

    def collect_task_answer(self):
        return self.collect(
            "fetch_task",
            {
                "task_id": self.task.task_id,
                "title": "T",
                "project_id": self.project.project_id,
            },
        )

    def index_pass(self):
        ingestion.ingest_entity_stream(iter_spotlight_answer_chunks())

    def found(self, *, client=None):
        res = (client or self.client).post(
            SEARCH_URL, {"query": "ship", "team_id": self.tid}, format="json"
        )
        self.assertEqual(res.status_code, 200, res.data)
        return [
            r["entity_id"].split(":", 1)[1]
            for r in res.data["results"]
            if r["entity_type"] == "spotlight_answer"
        ]


class ProjectAccessTests(AnswerAccessTestCase):
    def test_a_removed_project_member_no_longer_finds_the_answer(self):  # reproduction
        run = self.collect_task_answer()
        self.assertEqual(self.found(client=self.client2), [str(run.run_id)])

        ProjectMembers.objects.get(project=self.project, attendee=self.user2).delete()

        self.assertEqual(self.found(client=self.client2), [])
        self.index_pass()
        self.assertEqual(self.found(client=self.client2), [])
        # The people who can still read the source keep the answer.
        self.assertEqual(self.found(), [str(run.run_id)])

    def test_access_given_back_shows_the_answer_again(self):
        run = self.collect_task_answer()
        ProjectMembers.objects.get(project=self.project, attendee=self.user2).delete()
        self.assertEqual(self.found(client=self.client2), [])

        ProjectMembers.objects.create(project=self.project, attendee=self.user2)

        self.assertEqual(self.found(client=self.client2), [str(run.run_id)])

    def test_the_asker_who_lost_access_no_longer_finds_it_either(self):
        self.collect_task_answer()
        ProjectMembers.objects.get(project=self.project, attendee=self.user).delete()
        ProjectMaster.objects.filter(pk=self.project.pk).update(owner=self.user2)

        self.assertEqual(self.found(), [])

    def test_a_removed_team_member_is_refused_the_team(self):
        self.collect_task_answer()
        ProjectMembers.objects.filter(attendee=self.user2).delete()
        TeamMembers.objects.filter(team=self.team, attendee=self.user2).delete()

        res = self.client2.post(SEARCH_URL, {"query": "ship", "team_id": self.tid}, format="json")

        self.assertEqual(res.status_code, 404)


class NoteAccessTests(AnswerAccessTestCase):
    def setUp(self):
        super().setUp()
        self.note = PersonalNoteMaster.objects.create(team=self.team, owner=self.user, title="Plan")
        self.grant = NotePermissionMaster.objects.create(
            team=self.team,
            user=self.user2,
            note_id=self.note.note_id,
            note_type=1,
            role_id=3,
        )

    def collect_note_answer(self):
        return self.collect(
            "fetch_note",
            {"note_id": self.note.note_id, "note_type": "personal", "title": "Plan"},
        )

    def test_an_unshared_note_takes_the_answer_with_it(self):  # reproduction
        run = self.collect_note_answer()
        self.assertEqual(self.found(client=self.client2), [str(run.run_id)])

        self.grant.delete()

        self.assertEqual(self.found(client=self.client2), [])
        self.index_pass()
        self.assertEqual(self.found(client=self.client2), [])
        self.assertEqual(self.found(), [str(run.run_id)])

    def test_a_deleted_note_hides_the_answer_from_everyone(self):
        self.collect_note_answer()

        self.note.delete()

        self.assertEqual(self.found(), [])
        self.assertEqual(self.found(client=self.client2), [])

    def test_a_team_folder_made_private_takes_the_answer_with_it(self):
        folder = PersonalNoteFolder.objects.create(
            team=self.team,
            owner=self.user,
            name="Wiki",
            scope=PersonalNoteFolder.SCOPE_TEAM,
            visibility=PersonalNoteFolder.VISIBILITY_PUBLIC,
        )
        self.grant.delete()
        PersonalNoteMaster.objects.filter(pk=self.note.pk).update(folder_id=folder.folder_id)
        run = self.collect_note_answer()
        self.assertEqual(self.found(client=self.client2), [str(run.run_id)])

        folder.visibility = PersonalNoteFolder.VISIBILITY_PRIVATE
        folder.save()

        self.assertEqual(self.found(client=self.client2), [])
        self.assertEqual(self.found(), [str(run.run_id)])


class ChatAccessTests(AnswerAccessTestCase):
    def test_someone_who_left_the_group_chat_no_longer_finds_the_answer(self):
        channel = Channel.objects.create(team=self.team, kind=ChannelKind.GM, title="G")
        ChannelMember.objects.create(channel=channel, user=self.user)
        member = ChannelMember.objects.create(channel=channel, user=self.user2)
        run = self.collect("fetch_chat_thread", {"chat_type": "gm", "chat_id": str(channel.id)})
        self.assertEqual(self.found(client=self.client2), [str(run.run_id)])

        member.is_deleted = True
        member.save()

        self.assertEqual(self.found(client=self.client2), [])
        self.assertEqual(self.found(), [str(run.run_id)])

    def test_a_chat_of_a_deleted_project_has_no_audience(self):
        channel, _ = Channel.objects.get_or_create(
            project=self.project, kind=ChannelKind.PM, defaults={"team": self.team}
        )
        source = {"entity_type": "chat", "chat_type": "pm", "chat_id": str(channel.id)}
        self.assertEqual(source_acl_user_ids(source), {self.uid, self.uid2})

        ProjectMaster.objects.filter(pk=self.project.pk).update(is_deleted=True)

        self.assertIsNone(source_acl_user_ids(source))


class DeletedSourceTests(AnswerAccessTestCase):
    def assert_hidden_from_both(self):
        self.assertEqual(self.found(), [])
        self.assertEqual(self.found(client=self.client2), [])

    def test_a_deleted_task(self):  # reproduction
        run = self.collect_task_answer()
        self.assertEqual(self.found(client=self.client2), [str(run.run_id)])

        TaskMaster.objects.filter(pk=self.task.pk).update(is_deleted=True)

        self.assert_hidden_from_both()

    def test_a_deleted_project(self):  # reproduction
        self.collect_task_answer()

        ProjectMaster.objects.filter(pk=self.project.pk).update(is_deleted=True)

        self.assert_hidden_from_both()

    def test_a_task_moved_to_a_project_the_reader_is_not_on(self):
        run = self.collect_task_answer()
        other = ProjectMaster.objects.create(
            team=self.team,
            project_name="Other",
            owner=self.user,
            project_system_user=self.user,
        )
        ProjectMembers.objects.create(project=other, attendee=self.user)

        TaskMaster.objects.filter(pk=self.task.pk).update(project=other)

        self.assertEqual(self.found(client=self.client2), [])
        self.assertEqual(self.found(), [str(run.run_id)])


class MilestoneSourceTests(AnswerAccessTestCase):
    def setUp(self):
        super().setUp()
        self.milestone = MilestoneMaster.objects.create(
            team=self.team, project=self.project, title="M"
        )

    def source(self):
        mid = self.milestone.milestone_id
        return {
            "entity_type": "milestone",
            "entity_id": f"milestone:{mid}",
            "project_id": str(self.project.project_id),
        }

    def test_a_live_milestone_is_read_by_the_project(self):
        self.assertEqual(source_acl_user_ids(self.source()), {self.uid, self.uid2})

    def test_a_deleted_milestone_has_no_audience(self):
        self.milestone.is_deleted = True
        self.milestone.save()

        self.assertIsNone(source_acl_user_ids(self.source()))

    def test_a_moved_milestone_is_judged_by_the_project_it_is_in_now(self):
        source = self.source()
        other = ProjectMaster.objects.create(
            team=self.team,
            project_name="Other",
            owner=self.user,
            project_system_user=self.user,
        )
        ProjectMembers.objects.create(project=other, attendee=self.user)
        self.milestone.project = other
        self.milestone.save()

        self.assertEqual(source_acl_user_ids(source), {self.uid})


class FailClosedTests(AnswerAccessTestCase):
    def test_a_hit_that_cannot_be_judged_is_not_shown(self):
        self.collect_task_answer()
        with mock.patch.object(shared_answers, "judge_run", side_effect=RuntimeError("boom")):
            self.assertEqual(self.found(), [])

    def test_a_hit_whose_run_is_gone_is_not_shown(self):
        run = self.collect_task_answer()
        AgentRun.objects.filter(pk=run.pk).delete()

        self.assertEqual(self.found(), [])

    def test_a_hit_with_a_malformed_id_is_not_shown(self):
        self.other_rows = [{"entity_type": "spotlight_answer", "entity_id": "spotlight_answer:x"}]

        self.assertEqual(self.found(), [])

    def test_an_asker_who_stopped_sharing_is_not_shown(self):
        self.collect_task_answer()
        type(self.user).objects.filter(pk=self.user.pk).update(share_answers_with_team=False)

        self.assertEqual(self.found(), [])

    def test_other_results_are_left_as_they_are(self):
        self.other_rows = [{"entity_type": "task", "entity_id": "task:999999"}]
        with mock.patch.object(shared_answers, "judge_run") as judge:
            res = self.client.post(
                SEARCH_URL, {"query": "ship", "team_id": self.tid}, format="json"
            )

        self.assertEqual(res.data["results"], self.other_rows)
        judge.assert_not_called()


class CostAndLimitTests(AnswerAccessTestCase):
    def hit(self, run):
        return {"entity_type": "spotlight_answer", "entity_id": f"spotlight_answer:{run.run_id}"}

    def read(self, hits):
        return shared_answers.readable_hits(hits, team_id=self.tid, user_id=self.uid)

    def test_a_source_shared_by_several_answers_is_looked_up_once(self):
        runs = [self.collect_task_answer() for _ in range(3)]
        with mock.patch.object(
            source_visibility, "source_acl_user_ids", wraps=source_visibility.source_acl_user_ids
        ) as lookup:
            shown = self.read([self.hit(r) for r in runs])

        self.assertEqual(len(shown), 3)
        # The task, and the project that a full task read adds; once each for the three answers.
        self.assertEqual(lookup.call_count, 2)

    def test_hits_past_the_limit_are_left_out(self):
        runs = [self.collect_task_answer() for _ in range(3)]
        with mock.patch.object(shared_answers, "MAX_JUDGED_HITS", 2):
            shown = self.read([self.hit(r) for r in runs])

        self.assertEqual(shown, [self.hit(r) for r in runs[:2]])

    def test_one_run_with_an_unusable_asker_does_not_hide_the_others(self):
        good, bad = self.collect_task_answer(), self.collect_task_answer()
        AgentRun.objects.filter(pk=bad.pk).update(user_id="not-a-user-id")

        self.assertEqual(self.read([self.hit(good), self.hit(bad)]), [self.hit(good)])
