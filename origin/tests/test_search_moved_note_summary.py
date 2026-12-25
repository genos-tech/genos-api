"""A task note's summary follows its note in search when the note changes project.

The move marks the destination project, so the next incremental pass rewrites the summary's
project, team and readers. OpenSearch and the embedder are never touched.
"""

import datetime as dt
from unittest import mock

from django.utils import timezone

from origin.models.common.team_models import TeamMaster
from origin.models.note.task_note_models import TaskNoteMaster
from origin.models.project.prj_models import ProjectMaster, ProjectMembers
from origin.models.task.task_models import TaskMaster
from origin.search_engine import acl_dirty, ingestion
from origin.search_engine.chunkers.base import NOTE_TYPE_TASK
from origin.search_engine.chunkers.note_summary_chunker import iter_note_summary_chunks
from origin.search_engine.models import NoteSummary, SearchAclDirty
from origin.services.task_project_move import relocate_task_satellites
from origin.tests.test_base import BaseAPITestCase

FUTURE = timezone.now() + dt.timedelta(days=1)


class _Base(BaseAPITestCase):
    """`user` is on Alpha and Beta, `user2` on Alpha only. `user` wrote a note and a sub-note
    on a task of Alpha, each with a summary older than any reindex window."""

    def setUp(self):
        super().setUp()
        self.alpha = self._project("Alpha", self.user, self.user2)
        self.beta = self._project("Beta", self.user)
        self.task = self._task(self.alpha)
        self.note = self._note(self.task)
        self.child = self._note(self.task, parent_note_id=self.note.note_id)
        for note in (self.note, self.child):
            NoteSummary.objects.create(
                team_id=str(self.team.team_id),
                note_type=NOTE_TYPE_TASK,
                note_id=note.note_id,
                summary_text="what the note says",
            )
        NoteSummary.objects.update(ts_updated_at=timezone.now() - dt.timedelta(days=30))
        SearchAclDirty.objects.all().delete()

    def _project(self, name, *members, team=None):
        team = team or self.team
        project = ProjectMaster.objects.create(team=team, project_name=name, owner=self.user)
        for member in members:
            ProjectMembers.objects.create(team=team, project=project, attendee=member)
        return project

    def _task(self, project):
        return TaskMaster.objects.create(
            team=project.team, project=project, title="Roadmap", status="open"
        )

    def _note(self, task, **fields):
        return TaskNoteMaster.objects.create(
            team=task.team,
            owner=self.user,
            project=task.project,
            task=task,
            title="Plan",
            body=[],
            **fields,
        )

    def _move_task(self, project):
        relocate_task_satellites(
            [self.task.task_id], project_id=project.project_id, team_id=project.team_id
        )

    def _summaries(self):
        """note_id → chunk, as the next incremental pass would write them."""
        return {
            int(batch.chunks[0].note_id): batch.chunks[0]
            for batch in iter_note_summary_chunks(since=FUTURE, dirty=acl_dirty.claim())
        }

    def assertSummariesFiledIn(self, project):
        chunks = self._summaries()
        self.assertEqual(set(chunks), {self.note.note_id, self.child.note_id})
        for chunk in chunks.values():
            self.assertEqual(chunk.project_id, str(project.project_id))
            self.assertEqual(chunk.team_id, str(project.team_id))
            self.assertEqual(chunk.acl_user_ids, [str(self.user.id)])


class TestTaskMove(_Base):
    def test_the_summaries_are_rewritten_for_the_destination(self):
        self._move_task(self.beta)
        self.assertSummariesFiledIn(self.beta)

    def test_a_move_to_another_team_refiles_the_summaries_under_it(self):
        other = TeamMaster.objects.create(team_name="Other team", owner=self.user)
        gamma = self._project("Gamma", self.user, team=other)
        self._move_task(gamma)
        self.assertSummariesFiledIn(gamma)

    def test_a_move_within_the_project_marks_nothing(self):
        self._move_task(self.alpha)
        self.assertFalse(SearchAclDirty.objects.exists())

    def test_the_incremental_pass_narrows_the_indexed_readers_without_re_embedding(self):
        with (
            mock.patch.object(
                ingestion, "embed_texts", side_effect=lambda texts: [[0.1] * 8 for _ in texts]
            ) as embed,
            mock.patch.object(ingestion, "_bulk_index") as bulk,
            mock.patch.object(
                ingestion, "get_active_embedding_model_name", return_value="test-embed-v1"
            ),
            mock.patch.object(ingestion, "get_index_alias", return_value="rag-test"),
            mock.patch.object(ingestion, "get_client"),
            mock.patch.object(ingestion.os_helpers, "bulk", return_value=(0, [])),
        ):
            ingestion.ingest_all(entity_types=["note_summary"])
            embed.reset_mock()
            bulk.reset_mock()
            self._move_task(self.beta)
            stats = ingestion.ingest_all(
                since=FUTURE, entity_types=["note_summary"], dirty=acl_dirty.claim()
            )
        self.assertEqual(stats.errors, [])
        embed.assert_not_called()
        docs = [op["doc"] for call in bulk.call_args_list for op in call.args[0]]
        self.assertEqual([d["acl_user_ids"] for d in docs], [[str(self.user.id)]] * 2)


class TestNoteMove(_Base):
    def _move_note(self, task):
        self.authenticate(self.user)
        res = self.client.put(
            "/api/v2/note/task/move/",
            {
                "team_id": str(self.team.team_id),
                "user_id": str(self.user.id),
                "note_id": self.note.note_id,
                "task_id": task.task_id,
            },
            format="json",
        )
        self.assertEqual(res.status_code, 200, res.content)

    def test_the_summaries_are_rewritten_for_the_destination(self):
        self._move_note(self._task(self.beta))
        self.assertSummariesFiledIn(self.beta)

    def test_a_move_within_the_project_marks_nothing(self):
        self._move_note(self._task(self.alpha))
        self.assertFalse(SearchAclDirty.objects.exists())
