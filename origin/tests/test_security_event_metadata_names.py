"""A project's name or a chat's title in a security row's metadata is not sent to a reader (MIP-3042).

Several rows keep the NAME next to the id in their metadata: `member.added`, `member.removed`
and `role.changed` for a project (`project`), `member.removed` for a group chat and a soft
`channel.deleted` (`channel`). The log keeps ids and never names (`archive.py`): a project can be
private and hidden (its name is unknown to non-members, MIP-1699) and a chat private, and the team
owner who reads the log is not always a member of either. Their browser used to receive the name
all the same, in `metadata`, though the app never shows it.

The two lists (`GET /api/v2/team/security-events/` and `/api/v2/user/security-events/`) now leave
those two keys out. The stored row keeps them, and every other key is returned as before.
"""

from origin.models.common.security_event_models import (
    SecurityAction,
    SecurityEvent,
    SecuritySource,
)
from origin.services.security_events import record_security_event
from origin.tests.test_base import BaseAPITestCase

TEAM_URL = "/api/v2/team/security-events/"
OWN_URL = "/api/v2/user/security-events/"

HIDDEN = "Secret reorganisation"
PRIVATE_CHAT = "Layoffs, leads only"


class NamesAreNotSentToTheReader(BaseAPITestCase):
    def setUp(self):
        super().setUp()
        self.team.owner = self.user
        self.team.save(update_fields=["owner"])
        self.authenticate(self.user)

    def _team_rows(self):
        res = self.client.get(TEAM_URL, {"team_id": str(self.team.team_id)})
        self.assertEqual(res.status_code, 200, getattr(res, "data", None))
        return {e["id"]: e for e in res.data["events"]}

    def _record(self, action, metadata, **kw):
        kw.setdefault("team_id", self.team.team_id)
        kw.setdefault("actor", self.user)
        return record_security_event(action, metadata=metadata, **kw)

    # ── each row that carries a name ──────────────────────────────────

    def test_a_member_added_to_a_project_is_sent_without_its_name(self):
        row = self._record(
            SecurityAction.MEMBER_ADDED,
            {"project_id": 7, "project": HIDDEN, "via": "direct"},
            target_type="user",
            target_id=str(self.user2.pk),
        )

        shown = self._team_rows()[row.event_id]

        self.assertEqual(shown["metadata"], {"project_id": 7, "via": "direct"})

    def test_a_member_removed_from_a_project_keeps_what_the_app_reads(self):
        row = self._record(
            SecurityAction.MEMBER_REMOVED,
            {
                "via": "removed",
                "scope": "project",
                "project_id": 7,
                "project": HIDDEN,
                "role": "editor",
                "unassigned": 2,
            },
            target_type="user",
            target_id=str(self.user2.pk),
        )

        shown = self._team_rows()[row.event_id]["metadata"]

        self.assertEqual(
            shown,
            {
                "via": "removed",
                "scope": "project",
                "project_id": 7,
                "role": "editor",
                "unassigned": 2,
            },
        )

    def test_a_member_removed_from_a_group_chat_is_sent_without_its_title(self):
        row = self._record(
            SecurityAction.MEMBER_REMOVED,
            {
                "via": "removed",
                "scope": "chat",
                "channel_id": "5b0d7a4e-1c1d-4a52-9d57-1f3b0c1e9a10",
                "channel": PRIVATE_CHAT,
            },
            target_type="user",
            target_id=str(self.user2.pk),
        )

        shown = self._team_rows()[row.event_id]["metadata"]

        self.assertEqual(
            shown,
            {
                "via": "removed",
                "scope": "chat",
                "channel_id": "5b0d7a4e-1c1d-4a52-9d57-1f3b0c1e9a10",
            },
        )

    def test_a_role_change_in_a_project_is_sent_without_its_name(self):
        row = self._record(
            SecurityAction.ROLE_CHANGED,
            {
                "scope": "project",
                "project_id": 7,
                "project": HIDDEN,
                "from": "viewer",
                "to": "editor",
            },
            target_type="user",
            target_id=str(self.user2.pk),
        )

        shown = self._team_rows()[row.event_id]["metadata"]

        self.assertEqual(
            shown, {"scope": "project", "project_id": 7, "from": "viewer", "to": "editor"}
        )

    def test_a_link_caused_removal_is_sent_without_the_project_name(self):
        row = self._record(
            SecurityAction.MEMBER_REMOVED,
            {"via": "group_link", "scope": "project", "project_id": 7, "project": HIDDEN},
            target_type="user",
            target_id=str(self.user2.pk),
        )

        shown = self._team_rows()[row.event_id]["metadata"]

        self.assertEqual(shown, {"via": "group_link", "scope": "project", "project_id": 7})

    def test_a_deleted_chat_is_sent_without_its_title_in_the_metadata(self):
        row = self._record(
            SecurityAction.CHANNEL_DELETED,
            {"channel_id": "c1", "channel": PRIVATE_CHAT, "mode": "soft", "members": 4},
            target_type="channel",
            target_id="c1",
        )

        shown = self._team_rows()[row.event_id]["metadata"]

        self.assertEqual(shown, {"channel_id": "c1", "mode": "soft", "members": 4})

    # ── nothing else changes ──────────────────────────────────────────

    def test_no_name_is_anywhere_in_what_leaves_the_server(self):
        self._record(SecurityAction.MEMBER_ADDED, {"project_id": 7, "project": HIDDEN, "via": "x"})
        self._record(SecurityAction.MEMBER_REMOVED, {"channel": PRIVATE_CHAT, "scope": "chat"})

        res = self.client.get(TEAM_URL, {"team_id": str(self.team.team_id)})

        self.assertNotIn(HIDDEN, repr(res.data))
        self.assertNotIn(PRIVATE_CHAT, repr(res.data))
        self.assertNotIn(HIDDEN, res.content.decode())
        self.assertNotIn(PRIVATE_CHAT, res.content.decode())

    def test_the_stored_row_keeps_the_names(self):
        row = self._record(
            SecurityAction.MEMBER_ADDED, {"project_id": 7, "project": HIDDEN, "via": "direct"}
        )
        self._team_rows()

        stored = SecurityEvent.objects.get(event_id=row.event_id)

        self.assertEqual(stored.metadata["project"], HIDDEN)

    def test_every_other_key_and_every_other_row_is_as_it_was(self):
        deleted = self._record(
            SecurityAction.MCP_DESTRUCTIVE, {"tool": "delete_task", "outcome": "refused"}
        )
        key = self._record(
            SecurityAction.API_KEY_CREATED, {"scope": "read", "expires_at": None, "reason": "ci"}
        )
        added = self._record(SecurityAction.MEMBER_ADDED, {"via": "invite", "role": "editor"})

        shown = self._team_rows()

        self.assertEqual(
            shown[deleted.event_id]["metadata"], {"tool": "delete_task", "outcome": "refused"}
        )
        self.assertEqual(
            shown[key.event_id]["metadata"], {"scope": "read", "expires_at": None, "reason": "ci"}
        )
        self.assertEqual(shown[added.event_id]["metadata"], {"via": "invite", "role": "editor"})

    def test_a_target_label_is_not_touched(self):
        """A soft-deleted chat keeps its title as the row's target label on purpose (MIP-1584);
        this change is about the metadata copies only."""
        row = self._record(
            SecurityAction.CHANNEL_DELETED,
            {"channel": PRIVATE_CHAT, "mode": "soft"},
            target_type="channel",
            target_id="c1",
            target_label=PRIVATE_CHAT,
        )

        shown = self._team_rows()[row.event_id]

        self.assertEqual(shown["targetLabel"], PRIVATE_CHAT)
        self.assertNotIn("channel", shown["metadata"])

    def test_a_key_that_merely_contains_the_word_is_kept(self):
        row = self._record(
            SecurityAction.MEMBER_ADDED,
            {"project_id": 7, "projects": 3, "channel_id": "c1", "channels": 2},
        )

        shown = self._team_rows()[row.event_id]["metadata"]

        self.assertEqual(shown, {"project_id": 7, "projects": 3, "channel_id": "c1", "channels": 2})

    def test_a_row_with_no_metadata_and_one_whose_metadata_is_not_an_object_still_list(self):
        none = self._record(SecurityAction.SIGNOUT, None)
        # The record helper only writes objects, so write one that is not directly.
        listed = SecurityEvent.objects.create(
            action=SecurityAction.SIGNOUT,
            team_id=self.team.team_id,
            actor_id=self.user.pk,
            metadata=["not", "an", "object"],
        )

        shown = self._team_rows()

        self.assertEqual(shown[none.event_id]["metadata"], {})
        self.assertEqual(shown[listed.event_id]["metadata"], ["not", "an", "object"])

    def test_a_support_row_is_still_empty(self):
        """The stricter rule for support rows (MIP-3023) is not loosened."""
        row = self._record(
            SecurityAction.OPERATOR_TEAM_KEYS_REVOKED,
            {"reason": "leak", "operator": "ken", "project": HIDDEN},
            actor=None,
            actor_label="operator:ken",
            force_source=SecuritySource.OPERATOR,
        )

        self.assertEqual(self._team_rows()[row.event_id]["metadata"], {})

    # ── the person's own list shares the serializer ───────────────────

    def test_the_persons_own_list_leaves_the_names_out_too(self):
        row = record_security_event(
            SecurityAction.SIGNIN_SUCCEEDED,
            actor=self.user,
            metadata={"method": "password", "project": HIDDEN, "channel": PRIVATE_CHAT},
        )

        res = self.client.get(OWN_URL)

        self.assertEqual(res.status_code, 200, getattr(res, "data", None))
        shown = {e["id"]: e for e in res.data["events"]}[row.event_id]
        self.assertEqual(shown["metadata"], {"method": "password"})
