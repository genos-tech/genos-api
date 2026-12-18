"""Finding notes by tag (MIP-3277): the tag names are in the note's index chunks, a search takes a
`note_tags` filter, and a tag change refreshes the index.

What is pinned:

- a tagged note's chunks carry the case-folded tag names, an untagged note's carry none, for personal
  and task notes alike;
- the filter is one `terms` clause on `note_tags`, added next to (never instead of) the team and ACL
  clauses, so a note the viewer cannot read stays out; no tag asked for adds no clause;
- `search_knowledge_base` hands the names to `search`, refuses a value that is not a list of names,
  and the Spotlight endpoint does the same;
- tagging a note, renaming a tag and deleting a tag each re-index the notes concerned, and a change
  of the colour alone does not.
"""

from unittest import mock

from django.test import SimpleTestCase

from origin.models.note.common_note_models import NoteTag
from origin.search_engine.agent.tools.base import ToolContext, ToolError
from origin.search_engine.agent.tools.search_kb import SEARCH_KNOWLEDGE_BASE
from origin.search_engine.chunkers.base import Chunk
from origin.search_engine.chunkers.note_chunker import (
    iter_personal_note_chunks,
    iter_task_note_chunks,
)
from origin.search_engine.search import _build_filter, normalise_note_tags
from origin.services import after_save, note_tags
from origin.tests.test_note_tags import TAG_URL, Base
from origin.views.utils.note_role import NOTE_TYPE_PERSONAL, NOTE_TYPE_TASK

REFRESH = "origin.search_engine.chunkers.note_chunker.refresh_notes"


def _tags_of(entities):
    return [c.note_tags for e in entities for c in e.chunks]


class FilterShapeTests(SimpleTestCase):
    def test_a_tag_filter_sits_next_to_the_acl_clauses(self):
        filt = _build_filter("team-1", "user-1", None, None, None, note_tags=["Decision", " plan "])
        self.assertIn({"terms": {"note_tags": ["decision", "plan"]}}, filt)
        self.assertIn({"term": {"team_id": "team-1"}}, filt)
        self.assertTrue(any("acl_user_ids" in (c.get("terms") or {}) for c in filt))

    def test_no_tag_adds_no_clause(self):
        for asked in (None, [], [" "]):
            filt = _build_filter("team-1", "user-1", None, None, None, note_tags=asked)
            self.assertFalse(any("note_tags" in (c.get("terms") or {}) for c in filt))

    def test_names_are_folded_and_repeats_dropped(self):
        self.assertEqual(
            normalise_note_tags(["Decision", "DECISION", "Plan"]), ["decision", "plan"]
        )

    def test_the_chunk_stores_a_stable_list_or_nothing(self):
        def chunk(**kw):
            return Chunk(
                chunk_id="c",
                entity_type="note",
                entity_id="note:personal:1",
                chunk_type="x",
                team_id="t",
                acl_user_ids=[],
                title="t",
                search_text="s",
                snippet_text="s",
                **kw,
            )

        self.assertEqual(
            chunk(note_tags=["plan", "decision", "plan"]).note_tags, ["decision", "plan"]
        )
        self.assertIsNone(chunk(note_tags=[]).note_tags)
        self.assertNotIn("note_tags", chunk().to_dict())


class IndexedTagsTests(Base):
    def test_personal_notes_carry_their_tags_untagged_ones_none(self):
        tagged = self.personal_note(title="Decision: use Postgres", body=[])
        plain = self.personal_note(title="Lunch menu", body=[])
        self.set_tags(tagged, [self.default("decision").tag_id, self.default("plan").tag_id])
        by_entity = {
            e.entity_id: e
            for e in iter_personal_note_chunks(note_ids=[tagged.note_id, plain.note_id])
        }
        self.assertEqual(
            _tags_of([by_entity[f"note:personal:{tagged.note_id}"]]), [["decision", "plan"]]
        )
        self.assertEqual(_tags_of([by_entity[f"note:personal:{plain.note_id}"]]), [None])

    def test_task_notes_carry_their_tags(self):
        _project, note = self.project_with_task_note()
        self.set_tags(note, [self.default("findings").tag_id], NOTE_TYPE_TASK)
        self.assertEqual(_tags_of(iter_task_note_chunks(note_ids=[note.note_id])), [["findings"]])

    def test_a_removed_tag_leaves_the_chunk(self):
        note = self.personal_note(title="Spec", body=[])
        self.set_tags(note, [self.default("plan").tag_id])
        self.set_tags(note, [])
        self.assertEqual(_tags_of(iter_personal_note_chunks(note_ids=[note.note_id])), [None])


class RefreshOnChangeTests(Base):
    def test_tagging_refreshes_that_note_once_committed(self):
        note = self.personal_note()
        with mock.patch(REFRESH) as refresh, self.captureOnCommitCallbacks(execute=True):
            self.set_tags(note, [self.default("decision").tag_id])
        refresh.assert_called_once_with(NOTE_TYPE_PERSONAL, {note.note_id})

    def test_saving_the_same_tags_again_refreshes_nothing(self):
        note = self.personal_note()
        self.set_tags(note, [self.default("decision").tag_id])
        with mock.patch(REFRESH) as refresh, self.captureOnCommitCallbacks(execute=True):
            self.set_tags(note, [self.default("decision").tag_id])
        refresh.assert_not_called()

    def test_a_rename_refreshes_the_notes_with_the_tag_a_recolour_does_not(self):
        tag = self.default("plan")
        personal = self.personal_note()
        _project, task_note = self.project_with_task_note()
        self.set_tags(personal, [tag.tag_id])
        self.set_tags(task_note, [tag.tag_id], NOTE_TYPE_TASK)
        body = {"team_id": str(self.team.team_id), "tag_id": tag.tag_id}
        with mock.patch(REFRESH) as refresh, self.captureOnCommitCallbacks(execute=True):
            res = self.client.put(TAG_URL, {**body, "color": "#000000"}, format="json")
        self.assertEqual(res.status_code, 200, res.content)
        refresh.assert_not_called()
        with mock.patch(REFRESH) as refresh, self.captureOnCommitCallbacks(execute=True):
            res = self.client.put(TAG_URL, {**body, "name": "Roadmap"}, format="json")
        self.assertEqual(res.status_code, 200, res.content)
        self.assertEqual(
            sorted((c.args[0], sorted(c.args[1])) for c in refresh.call_args_list),
            [(NOTE_TYPE_PERSONAL, [personal.note_id]), (NOTE_TYPE_TASK, [task_note.note_id])],
        )

    def test_a_delete_refreshes_the_notes_that_had_the_tag(self):
        tag = NoteTag.objects.create(team=self.team, name="Retro")
        note = self.personal_note()
        self.set_tags(note, [tag.tag_id])
        with mock.patch(REFRESH) as refresh, self.captureOnCommitCallbacks(execute=True):
            res = self.client.delete(f"{TAG_URL}?team_id={self.team.team_id}&tag_id={tag.tag_id}")
        self.assertEqual(res.status_code, 200, res.content)
        refresh.assert_called_once_with(NOTE_TYPE_PERSONAL, {note.note_id})

    def test_a_small_set_is_refreshed_inline(self):
        pairs = [(NOTE_TYPE_PERSONAL, n) for n in range(1, note_tags.INLINE_REINDEX_NOTES + 1)]
        with (
            mock.patch(REFRESH) as refresh,
            mock.patch("origin.services.note_tags.after_save.submit") as submit,
        ):
            with self.captureOnCommitCallbacks(execute=True):
                note_tags.reindex_notes(pairs)
            refresh.assert_called_once()
            submit.assert_not_called()

    def test_a_large_set_is_handed_to_the_after_save_thread(self):
        pairs = [(NOTE_TYPE_PERSONAL, n) for n in range(1, note_tags.INLINE_REINDEX_NOTES + 2)]
        with (
            mock.patch(REFRESH) as refresh,
            mock.patch("origin.services.note_tags.after_save.submit") as submit,
        ):
            with self.captureOnCommitCallbacks(execute=True):
                note_tags.reindex_notes(pairs)
            refresh.assert_not_called()  # nothing ran in the request
            submit.assert_called_once()
            lane, _key, job = submit.call_args.args
            self.assertEqual(lane, after_save.REINDEX)
            job()  # what the thread runs: the same refresh, for every note
            refresh.assert_called_once_with(NOTE_TYPE_PERSONAL, set(range(1, len(pairs) + 1)))

    def test_a_failure_to_queue_is_swallowed_and_the_delete_still_succeeds(self):
        tag = NoteTag.objects.create(team=self.team, name="Retro")
        note = self.personal_note()
        self.set_tags(note, [tag.tag_id])
        with (
            mock.patch.object(note_tags, "INLINE_REINDEX_NOTES", 0),
            mock.patch(
                "origin.services.note_tags.after_save.submit", side_effect=RuntimeError("no thread")
            ),
            self.captureOnCommitCallbacks(execute=True),
        ):
            res = self.client.delete(f"{TAG_URL}?team_id={self.team.team_id}&tag_id={tag.tag_id}")
        self.assertEqual(res.status_code, 200, res.content)
        self.assertFalse(NoteTag.objects.filter(tag_id=tag.tag_id).exists())

    def test_reindexing_with_nothing_to_do_schedules_nothing(self):
        with mock.patch(REFRESH) as refresh, self.captureOnCommitCallbacks(execute=True):
            note_tags.reindex_notes([])
        refresh.assert_not_called()


class SearchToolTests(Base):
    def _ctx(self):
        return ToolContext(team_id=str(self.team.team_id), user_id=str(self.user.id))

    def test_the_tool_passes_the_tag_names_to_search(self):
        with mock.patch(
            "origin.search_engine.agent.tools.search_kb.search", return_value={"results": []}
        ) as search:
            SEARCH_KNOWLEDGE_BASE.run({"query": "database", "note_tags": ["Decision"]}, self._ctx())
            SEARCH_KNOWLEDGE_BASE.run({"query": "database"}, self._ctx())
        self.assertEqual(search.call_args_list[0].kwargs["note_tags"], ["Decision"])
        self.assertIsNone(search.call_args_list[1].kwargs["note_tags"])

    def test_a_value_that_is_not_a_list_of_names_is_refused(self):
        for bad in ("Decision", [1], {"a": 1}):
            with mock.patch("origin.search_engine.agent.tools.search_kb.search") as search:
                with self.assertRaises(ToolError):
                    SEARCH_KNOWLEDGE_BASE.run({"query": "x", "note_tags": bad}, self._ctx())
            search.assert_not_called()

    def test_the_spotlight_endpoint_passes_them_on_and_refuses_a_bad_value(self):
        body = {"query": "database", "team_id": str(self.team.team_id)}
        with mock.patch(
            "origin.search_engine.views.search", return_value={"results": []}
        ) as search:
            res = self.client.post(
                "/api/v2/search/", {**body, "note_tags": ["Plan"]}, format="json"
            )
        self.assertEqual(res.status_code, 200, res.content)
        self.assertEqual(search.call_args.kwargs["note_tags"], ["Plan"])
        res = self.client.post("/api/v2/search/", {**body, "note_tags": "Plan"}, format="json")
        self.assertEqual(res.status_code, 400)
