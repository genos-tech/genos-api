"""An @user or @group mention in a table cell is a mention like any other (MIP-2854)."""

from django.test import SimpleTestCase

from origin.models.note.common_note_models import NotePermissionMaster
from origin.models.note.personal_note_models import PersonalNoteFolder, PersonalNoteMaster
from origin.services.mention_extractor import (
    extract_all_mentions,
    extract_mention_group_ids,
    extract_mentioned_user_ids,
)
from origin.tests.test_base import BaseAPITestCase
from origin.views.utils.mention_handler import extractMentionedUsers
from origin.views.utils.note_role import NOTE_TYPE_PERSONAL, ROLE_OWNER


def _user(uid):
    return {"type": "mention", "props": {"userId": uid, "userName": "x"}}


def _group(gid):
    return {"type": "mentionGroup", "props": {"groupId": gid, "groupName": "g"}}


def _table(*cells):
    return {
        "type": "table",
        "content": {"type": "tableContent", "rows": [{"cells": list(cells)}]},
    }


class TableMentionExtractorTests(SimpleTestCase):
    # Both cell shapes BlockNote writes, and a table nested under a block.
    BODY = [
        _table([_user("u1")], {"type": "tableCell", "content": [_group("7")]}),
        {"type": "paragraph", "content": [], "children": [_table([_user("u2")])]},
    ]

    def test_every_extractor_reads_table_cells(self):
        self.assertEqual(extract_mentioned_user_ids(self.BODY), {"u1", "u2"})
        self.assertEqual(extract_mention_group_ids(self.BODY), {"7"})
        self.assertEqual(extract_all_mentions(self.BODY), ({"u1", "u2"}, {"7"}))
        handler = extractMentionedUsers()
        handler.extract(self.BODY)
        self.assertEqual(handler.mentioned_user_ids, {"u1", "u2"})
        self.assertEqual(handler.mentioned_group_ids, {"7"})

    def test_a_malformed_table_is_no_mention(self):
        for content in ({}, {"rows": 1}, {"rows": [1, {"cells": 2}, {"cells": [3, {}]}]}):
            body = [{"type": "table", "content": content}]
            self.assertEqual(extract_mentioned_user_ids(body), set(), content)


class TableMentionSaveTests(BaseAPITestCase):
    def setUp(self):
        super().setUp()
        self.authenticate()
        folder = PersonalNoteFolder.objects.create(
            team=self.team,
            owner=self.user,
            name="f",
            scope=PersonalNoteFolder.SCOPE_TEAM,
            visibility="public",
        )
        self.mention = _user(str(self.user2.id))
        self.note = PersonalNoteMaster.objects.create(
            team=self.team, owner=self.user, title="n", body=[], folder_id=folder.folder_id
        )
        NotePermissionMaster.objects.create(
            team=self.team,
            user=self.user,
            note_id=self.note.note_id,
            note_type=NOTE_TYPE_PERSONAL,
            role_id=ROLE_OWNER,
        )

    def _save(self, body):
        res = self.client.put(
            "/api/v2/note/personal/",
            {"note_id": self.note.note_id, "title": "n", "body": body},
            format="json",
        )
        self.assertEqual(res.status_code, 200, res.data)
        return res.data["newly_mentioned_user_ids"]

    def test_a_new_mention_in_a_table_is_new_once(self):
        body = [_table([self.mention])]
        self.assertEqual(self._save(body), [str(self.user2.id)])
        self.assertEqual(self._save(body), [])

    def test_a_mention_already_in_a_table_before_this_does_not_notify(self):
        body = [_table([self.mention])]
        PersonalNoteMaster.objects.filter(note_id=self.note.note_id).update(
            body=body, mentioned_user_ids=[]
        )

        self.assertEqual(self._save([*body, {"type": "paragraph", "content": []}]), [])
        self.note.refresh_from_db()
        self.assertEqual(self.note.mentioned_user_ids, [str(self.user2.id)])

    def test_removing_an_old_table_retracts_nothing(self):
        PersonalNoteMaster.objects.filter(note_id=self.note.note_id).update(
            body=[_table([self.mention])], mentioned_user_ids=[]
        )
        res = self.client.put(
            "/api/v2/note/personal/",
            {"note_id": self.note.note_id, "title": "n", "body": []},
            format="json",
        )
        self.assertEqual(res.data["removed_user_ids"], [])
