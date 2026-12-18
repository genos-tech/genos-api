"""The `tags` argument of `save_html_note` over MCP (MIP-3290), as `create_note` has it (MIP-3276).

What is pinned:

- a new HTML note takes tag NAMES (matched without regard to case) and the answer lists them;
- a replace (`note_id`) REPLACES the tags, `[]` clears them, and leaving `tags` out leaves them alone;
- a name the team has not got is refused BEFORE anything is written (no note, no new page, no tag);
- a bad `tags` value is refused before anything is written;
- the argument is published for `save_html_note` over MCP and the in-app registry tool is untouched.
"""

from __future__ import annotations

from origin.models.note.common_note_models import NoteTag, NoteTagLink
from origin.models.note.html_note_models import NoteHtmlRevision
from origin.models.note.personal_note_models import PersonalNoteMaster
from origin.search_engine.agent.tools import MCP_ONLY_REGISTRY, REGISTRY
from origin.tests.test_mcp_save_html_note import GOOD, HtmlBase
from origin.views.public.mcp import tools

SAVE = "save_html_note"
OTHER = GOOD.replace("Velocity dropped", "Velocity recovered")


class SaveHtmlNoteTags(HtmlBase):
    def names(self, note_id):
        return sorted(
            NoteTagLink.objects.filter(note_type=1, note_id=note_id).values_list(
                "tag__name", flat=True
            )
        )

    def test_a_new_note_takes_tag_names_in_any_case(self):
        made = self.save(tags=["decision", "Plan"])
        self.assertEqual(sorted(made["tags"]), ["Decision", "Plan"])
        self.assertEqual(self.names(made["note_id"]), ["Decision", "Plan"])
        self.assertIn("tags", made["changed_fields"])
        self.assertNotIn("tags_error", made)

    def test_an_unknown_name_is_refused_and_nothing_is_written(self):
        text = self.refused(
            SAVE, html=GOOD, note_type="personal", title="Nope", summary="x", tags=["Retro"]
        )
        self.assertIn("'Retro'", text)
        self.assertIn("Decision, Findings, Plan", text)
        self.assertIn("Nothing was changed", text)
        self.assertFalse(PersonalNoteMaster.objects.exists())
        self.assertFalse(NoteHtmlRevision.objects.exists())
        self.assertFalse(NoteTag.objects.filter(name="Retro").exists())

    def test_one_unknown_name_among_known_ones_refuses_the_whole_call(self):
        self.refused(
            SAVE,
            html=GOOD,
            note_type="personal",
            title="Nope",
            summary="x",
            tags=["Decision", "Retro"],
        )
        self.assertFalse(PersonalNoteMaster.objects.exists())
        self.assertFalse(NoteTagLink.objects.exists())

    def test_an_unknown_name_on_a_replace_leaves_the_page_and_the_tags_alone(self):
        made = self.save(tags=["Plan"])
        self.refused(
            SAVE, html=OTHER, note_type="personal", note_id=made["note_id"], tags=["Retro"]
        )
        self.assertEqual(NoteHtmlRevision.objects.filter(note_id=made["note_id"]).count(), 1)
        self.assertEqual(self.names(made["note_id"]), ["Plan"])

    def test_a_bad_value_is_refused_before_anything_is_written(self):
        for bad in ("Decision", [1], {"a": 1}):
            self.refused(SAVE, html=GOOD, note_type="personal", title="Nope", summary="x", tags=bad)
        self.assertFalse(PersonalNoteMaster.objects.exists())

    def test_a_replace_replaces_the_tags_clears_them_and_leaves_them_when_omitted(self):
        made = self.save(tags=["Plan"])
        nid = made["note_id"]
        again = self.ok(SAVE, html=OTHER, note_type="personal", note_id=nid, tags=["Findings"])
        self.assertEqual(again["tags"], ["Findings"])
        self.assertEqual(self.names(nid), ["Findings"])
        self.assertEqual(NoteHtmlRevision.objects.filter(note_id=nid).count(), 2)
        self.ok(SAVE, html=GOOD, note_type="personal", note_id=nid)
        self.assertEqual(self.names(nid), ["Findings"])
        cleared = self.ok(SAVE, html=OTHER, note_type="personal", note_id=nid, tags=[])
        self.assertEqual(cleared["tags"], [])
        self.assertEqual(self.names(nid), [])

    def test_without_tags_the_note_has_none_and_the_vocabulary_is_untouched(self):
        made = self.save()
        self.assertNotIn("tags", made)
        self.assertFalse(NoteTagLink.objects.exists())
        self.assertFalse(NoteTag.objects.exists())

    def test_the_argument_is_published_over_mcp_only(self):
        props = tools.describe(tools.BY_NAME[SAVE])["inputSchema"]["properties"]
        self.assertEqual(props["tags"]["type"], "array")
        tool = REGISTRY.get(SAVE) or MCP_ONLY_REGISTRY[SAVE]
        self.assertNotIn("tags", tool.parameters_schema["properties"])
