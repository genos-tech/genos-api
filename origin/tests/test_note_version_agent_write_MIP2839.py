"""A save after the in-app AI's write is a new version, not a rewrite of the AI's (MIP-2839)."""

from __future__ import annotations

from unittest import mock

from origin.middleware.current_user import acting_as
from origin.models.note.personal_note_models import PersonalNoteMaster
from origin.models.note.version_note_models import NoteVersionMaster
from origin.tests.test_base import BaseAPITestCase
from origin.views.utils.note_version import snapshot_note_version

PERSONAL = 1
APP = {"kind": "app"}
AGENT = {"kind": "agent"}


def blocks(text):
    return [{"type": "paragraph", "content": [{"type": "text", "text": text, "styles": {}}]}]


class AgentWriteVersionTests(BaseAPITestCase):
    def setUp(self):
        super().setUp()
        self.note = PersonalNoteMaster.objects.create(
            team=self.team, owner=self.user, title="Plan", body=blocks("start")
        )

    def save(self, text, via, **kwargs):
        with acting_as(self.user, via):
            return snapshot_note_version(
                team=self.team,
                editor=self.user,
                note_type=PERSONAL,
                note_id=self.note.note_id,
                title="Plan",
                body=blocks(text),
                **kwargs,
            )

    def bodies(self):
        rows = NoteVersionMaster.objects.filter(
            note_type=PERSONAL, note_id=self.note.note_id
        ).order_by("version_no")
        return [row.body[0]["content"][0]["text"] for row in rows]

    def test_a_save_after_an_agent_edit_is_a_new_version(self):
        self.save("ai text", AGENT, force_new=True)
        self.save("typed after", APP)
        self.assertEqual(self.bodies(), ["ai text", "typed after"])

    def test_a_save_after_a_note_the_agent_created_is_a_new_version(self):
        # `create_note` writes v1 without `force_new`.
        self.save("ai draft", AGENT)
        self.save("typed after", APP)
        self.assertEqual(self.bodies(), ["ai draft", "typed after"])

    def test_the_agent_is_not_folded_into_the_persons_row(self):
        self.save("typed", APP)
        self.save("ai text", AGENT)
        self.assertEqual(self.bodies(), ["typed", "ai text"])

    def test_two_agent_writes_stay_two_rows(self):
        self.save("first", AGENT)
        self.save("second", AGENT)
        self.assertEqual(self.bodies(), ["first", "second"])

    def test_the_persons_own_saves_still_fold(self):
        self.save("ai text", AGENT, force_new=True)
        self.save("typed", APP)
        self.save("typed more", APP)
        self.assertEqual(self.bodies(), ["ai text", "typed more"])

    def test_the_row_carries_no_via(self):
        row = self.save("ai text", AGENT)
        self.assertIsNone(row.via)
        self.assertTrue(row.no_fold)


class AgentToolThenAutosaveTests(BaseAPITestCase):
    """The same through the real tool and the real autosave request."""

    def test_both_texts_are_kept(self):
        from origin.models.note.common_note_models import NotePermissionMaster
        from origin.search_engine.agent.tools import ToolContext
        from origin.search_engine.agent.tools.update_note import UPDATE_NOTE
        from origin.views.utils.note_role import ROLE_OWNER

        note = PersonalNoteMaster.objects.create(
            team=self.team, owner=self.user, title="Plan", body=blocks("start")
        )
        NotePermissionMaster.objects.create(
            team=self.team,
            user=self.user,
            note_id=note.note_id,
            note_type=PERSONAL,
            role_id=ROLE_OWNER,
        )
        ctx = ToolContext(team_id=str(self.team.team_id), user_id=str(self.user.id))
        push = "origin.search_engine.agent.tools.update_note.push_note_body_now"
        with mock.patch(push), acting_as(self.user, AGENT):
            UPDATE_NOTE.run(
                {"note_type": "personal", "note_id": note.note_id, "content_text": "ai text"}, ctx
            )
        with acting_as(self.user, APP):
            snapshot_note_version(
                team=self.team,
                editor=self.user,
                note_type=PERSONAL,
                note_id=note.note_id,
                title="Plan",
                body=blocks("typed after"),
            )
        rows = NoteVersionMaster.objects.filter(note_type=PERSONAL, note_id=note.note_id)
        texts = [str(row.body) for row in rows.order_by("version_no")]
        self.assertEqual(len(texts), 3, texts)
        self.assertIn("ai text", texts[1])
        self.assertIn("typed after", texts[2])
