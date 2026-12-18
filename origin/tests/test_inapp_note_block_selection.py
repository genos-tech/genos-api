"""A selection from a note edits only its blocks (MIP-3275), behind `AGENT_INAPP_NOTE_BLOCK_TOOL`.

Pinned:

- the flag is off by default and a selection with no block ids is byte-identical to before (JSON and prompt text);
- `resolve_selected_blocks` keeps only the ids that are in the note the asker can read, reads the hash from the note
  (never from the browser), drops repeats and caps the list;
- the selection section names the ids, the hashes and the one rule, and only for a note source;
- the cheat-sheet line sends a partial change to `edit_note_block`, and with the flag off the prompt is unchanged;
- `edit_note_block` can be undone after approval (replace, insert_after) while the blocks are as the edit left them,
  refused when a person changed them since; a delete is not captured.
"""

from __future__ import annotations

import dataclasses
from types import SimpleNamespace
from unittest import mock

from django.conf import settings
from django.db import transaction
from django.test import SimpleTestCase

from origin.search_engine.agent import ask_refs, prompts, undo, undo_apply
from origin.search_engine.agent.tools import ToolContext
from origin.search_engine.agent.tools.edit_note_block import EDIT_NOTE_BLOCK_INAPP
from origin.views.public.mcp.note_blocks import _stored

from .test_mcp_note_block_edit import BlockBase

FLAG = "AGENT_INAPP_NOTE_BLOCK_TOOL"


def flag(on: bool):
    return mock.patch.dict(settings.SEARCH_ENGINE, {FLAG: on})


class SelectionShapeTests(SimpleTestCase):
    def test_a_selection_without_blocks_serialises_as_before(self):
        sel = ask_refs.Selection("hello", False, "note:personal:3")
        self.assertEqual(
            sel.as_json(), {"text": "hello", "truncated": False, "source": "note:personal:3"}
        )
        self.assertNotIn("Edit", ask_refs._selection_section(sel))
        self.assertNotIn("edit_note_block", ask_refs._selection_section(sel))

    def test_blocks_survive_the_round_trip_and_bad_entries_are_dropped(self):
        sel = ask_refs.Selection("hi", False, "note:personal:3", (("a", "h1"), ("b", "h2")))
        back = ask_refs.Selection.from_json(sel.as_json())
        self.assertEqual(back.blocks, (("a", "h1"), ("b", "h2")))
        junk = {"text": "hi", "blocks": [["a"], "x", [1, 2], ["ok", "h"]]}
        self.assertEqual(ask_refs.Selection.from_json(junk).blocks, (("ok", "h"),))

    def test_the_section_names_blocks_hashes_and_the_rule_for_a_note_source_only(self):
        sel = ask_refs.Selection("hi", False, "note:personal:3", (("b-para", "a" * 16),))
        text = ask_refs._selection_section(sel)
        self.assertIn("block_id=b-para block_hash=" + "a" * 16, text)
        self.assertIn("edit_note_block", text)
        self.assertIn("note_type='personal', note_id=3", text)
        self.assertIn("update_note only when the user asks to rewrite the whole note", text)
        other = dataclasses.replace(sel, source="task:5")
        self.assertNotIn("edit_note_block", ask_refs._selection_section(other))


class PromptTests(SimpleTestCase):
    def test_off_the_prompt_is_the_constant(self):
        with (
            flag(False),
            mock.patch.dict(settings.SEARCH_ENGINE, {"AGENT_CHEATSHEET_FROM_REGISTRY": False}),
        ):
            self.assertEqual(prompts.agent_system_prompt(), prompts.AGENT_SYSTEM_PROMPT)

    def test_on_a_partial_change_goes_to_the_block_tool_and_a_full_rewrite_stays(self):
        with (
            flag(True),
            mock.patch.dict(settings.SEARCH_ENGINE, {"AGENT_CHEATSHEET_FROM_REGISTRY": False}),
        ):
            text = prompts.agent_system_prompt()
        self.assertIn("edit_note_block on those", text)
        self.assertIn("A rewrite of the WHOLE note", text)
        self.assertIn("ONE update_note carrying", text)

    def test_the_tool_says_to_keep_unselected_words_and_to_say_when_stale(self):
        text = EDIT_NOTE_BLOCK_INAPP.description
        self.assertIn("keep the words of a block that were not selected", text)
        self.assertIn("offer to try again", text)


class ResolveBlocksTests(BlockBase):
    def setUp(self):
        super().setUp()
        self.ctx = ToolContext(team_id=str(self.team.team_id), user_id=str(self.user.id))

    def test_only_ids_in_the_note_are_kept_with_the_hash_from_the_note(self):
        got = ask_refs.resolve_selected_blocks(
            ["b-para", "nope", "b-para", 5, "b-last"], "personal", self.note.note_id, self.ctx
        )
        self.assertEqual([i for i, _ in got], ["b-para", "b-last"])
        self.assertEqual(
            got[0][1], _stored.block_hash(_stored.find_block(self.note.body, "b-para"))
        )

    def test_the_list_is_capped(self):
        many = [f"x{i}" for i in range(50)]
        self.assertEqual(
            ask_refs.resolve_selected_blocks(many, "personal", self.note.note_id, self.ctx), ()
        )
        self.assertLessEqual(ask_refs.MAX_SELECTED_BLOCKS, 20)

    def test_a_stranger_gets_nothing(self):
        stranger = ToolContext(
            team_id=str(self.team.team_id), user_id="00000000-0000-0000-0000-000000000000"
        )
        self.assertEqual(
            ask_refs.resolve_selected_blocks(["b-para"], "personal", self.note.note_id, stranger),
            (),
        )

    def test_not_a_list_gives_nothing(self):
        self.assertEqual(
            ask_refs.resolve_selected_blocks("b-para", "personal", self.note.note_id, self.ctx), ()
        )


class UndoTests(BlockBase):
    def setUp(self):
        super().setUp()
        self.ctx = ToolContext(
            team_id=str(self.team.team_id), user_id=str(self.user.id), capture_undo=True
        )
        self.no_doc()  # nobody has the note open: its stored body is edited

    def edit(self, **extra):
        return EDIT_NOTE_BLOCK_INAPP.run(self.args(**extra), self.ctx)

    def hash_of(self, block_id):
        return _stored.block_hash(_stored.find_block(self.fresh().body, block_id))

    def undoing(self):
        return undo_apply.Undoing(
            user=self.user, run=SimpleNamespace(team_id=self.team.team_id), step=None
        )

    def text_of(self, block_id):
        return _stored.inline_text(_stored.find_block(self.fresh().body, block_id)["content"])

    def test_a_replace_is_captured_and_put_back(self):
        before_other = _stored.find_block(self.fresh().body, "b-last")
        out = self.edit(
            block_id="b-para",
            op="replace",
            content_text="shorter",
            base_block_hash=self.hash_of("b-para"),
        )
        stored = undo.stored("edit_note_block", out[undo.UNDO_KEY])
        self.assertIsNotNone(stored)
        self.assertEqual(self.text_of("b-para"), "shorter")
        with transaction.atomic():
            outcome = undo_apply.undo_block_edit(self.undoing(), stored["image"])
        self.assertEqual(outcome.action, undo_apply.RESTORED)
        self.assertEqual(self.text_of("b-para"), "first paragraph")
        self.assertEqual(_stored.find_block(self.fresh().body, "b-last"), before_other)

    def test_an_undo_is_refused_when_a_person_changed_the_block_since(self):
        out = self.edit(
            block_id="b-para",
            op="replace",
            content_text="shorter",
            base_block_hash=self.hash_of("b-para"),
        )
        stored = undo.stored("edit_note_block", out[undo.UNDO_KEY])
        note = self.fresh()
        _stored.find_block(note.body, "b-para")["content"][0]["text"] = "typed by a person"
        note.save(update_fields=["body"])
        with self.assertRaises(undo_apply.UndoRefused) as raised, transaction.atomic():
            undo_apply.undo_block_edit(self.undoing(), stored["image"])
        self.assertEqual(raised.exception.code, undo_apply.CHANGED_SINCE)
        self.assertEqual(self.text_of("b-para"), "typed by a person")

    def test_an_insert_after_is_undone_by_removing_the_new_blocks(self):
        out = self.edit(block_id="b-para", op="insert_after", content_text="added line")
        stored = undo.stored("edit_note_block", out[undo.UNDO_KEY])
        self.assertIn("added line", str(self.fresh().body))
        with transaction.atomic():
            undo_apply.undo_block_edit(self.undoing(), stored["image"])
        self.assertNotIn("added line", str(self.fresh().body))

    def test_a_delete_and_a_replace_without_the_hash_are_not_captured(self):
        out = self.edit(block_id="b-last", op="delete")
        self.assertNotIn(undo.UNDO_KEY, out)
        out = self.edit(block_id="b-para", op="replace", content_text="no hash given")
        self.assertNotIn(undo.UNDO_KEY, out)

    def test_nothing_is_captured_unless_asked(self):
        plain = ToolContext(team_id=str(self.team.team_id), user_id=str(self.user.id))
        out = EDIT_NOTE_BLOCK_INAPP.run(
            self.args(
                block_id="b-para",
                op="replace",
                content_text="x",
                base_block_hash=self.hash_of("b-para"),
            ),
            plain,
        )
        self.assertNotIn(undo.UNDO_KEY, out)


class ApprovalCardTests(BlockBase):
    """The card carries the block's old text next to the proposed one (MIP-3275)."""

    def friendly(self, user_id, **extra):
        from origin.search_engine.agent.controller import _friendly_arguments  # noqa: PLC0415

        args = {"note_type": "personal", "note_id": self.note.note_id, "op": "replace", **extra}
        ctx = ToolContext(team_id=str(self.team.team_id), user_id=user_id)
        return _friendly_arguments(args, "edit_note_block", ctx=ctx, card=True)

    def test_the_old_text_of_the_block_is_on_the_card(self):
        out = self.friendly(str(self.user.id), block_id="b-para", content_text="new words")
        self.assertEqual(out["block_old_text"], "first paragraph")
        self.assertEqual(out["block_old_type"], "paragraph")
        self.assertEqual(out["content_text"], "new words")

    def test_an_unknown_block_or_a_stranger_gets_no_old_text(self):
        out = self.friendly(str(self.user.id), block_id="nope", content_text="x")
        self.assertNotIn("block_old_text", out)
        stranger = self.friendly(
            "00000000-0000-0000-0000-000000000000", block_id="b-para", content_text="x"
        )
        self.assertNotIn("block_old_text", stranger)
