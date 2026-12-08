"""What a security-log reader is told about a SUPPORT row (MIP-3023).

An incident-response command run at a shell (`operator_cutoff`, `operator_mfa_reset`, ...)
writes a row with source `operator`, the label `operator:<system user>` and, in its metadata,
that user name and the reason the operator typed. Two lists return security rows to people:

    GET /api/v2/team/security-events/   the team's owner
    GET /api/v2/user/security-events/   the person a row was done to

Neither reader is the operator. They are told that SUPPORT acted (the app words it from the
row's `source`), not who at support and not why. The stored row keeps all of it.

The other half matters as much: nothing else is stripped. A row of any other source keeps its
label and its metadata (the app reads `via` on `member.removed`, and the outcome of an AI-app
delete, from it).
"""

from django.contrib.auth import get_user_model

from origin.models.common.security_event_models import (
    SecurityAction,
    SecurityEvent,
    SecuritySource,
)
from origin.services.security_events import record_security_event
from origin.tests.test_base import BaseAPITestCase

User = get_user_model()

TEAM_URL = "/api/v2/team/security-events/"
OWN_URL = "/api/v2/user/security-events/"

OPERATOR = "ken.operator"
REASON = "token leaked in a gist"


class SupportRowsAreReadWithoutTheOperatorsNameOrReason(BaseAPITestCase):
    def setUp(self):
        super().setUp()
        self.team.owner = self.user
        self.team.save(update_fields=["owner"])
        self.authenticate(self.user)

    def _support_row(self, action=SecurityAction.OPERATOR_TEAM_KEYS_REVOKED, **kw):
        kw.setdefault("team_id", self.team.team_id)
        kw.setdefault("metadata", {"reason": REASON, "operator": OPERATOR, "api_keys_revoked": 3})
        return record_security_event(
            action,
            actor_label=f"operator:{OPERATOR}",
            force_source=SecuritySource.OPERATOR,
            **kw,
        )

    def _team_rows(self):
        res = self.client.get(TEAM_URL, {"team_id": str(self.team.team_id)})
        self.assertEqual(res.status_code, 200, getattr(res, "data", None))
        return {e["id"]: e for e in res.data["events"]}

    def _own_rows(self):
        res = self.client.get(OWN_URL)
        self.assertEqual(res.status_code, 200, getattr(res, "data", None))
        return {e["id"]: e for e in res.data["events"]}

    # ── the team owner's list ─────────────────────────────────────────

    def test_the_owner_is_not_told_who_at_support_acted_or_why(self):
        row = self._support_row()

        shown = self._team_rows()[row.event_id]

        self.assertEqual(shown["actorLabel"], "")
        self.assertEqual(shown["metadata"], {})
        # No trace of either anywhere in what leaves the server.
        self.assertNotIn(OPERATOR, repr(shown))
        self.assertNotIn(REASON, repr(shown))

    def test_the_row_is_still_a_support_row_for_the_app_to_word(self):
        row = self._support_row()

        shown = self._team_rows()[row.event_id]

        self.assertEqual(shown["source"], SecuritySource.OPERATOR)
        self.assertEqual(shown["action"], SecurityAction.OPERATOR_TEAM_KEYS_REVOKED)
        self.assertEqual(shown["actionLabel"], row.get_action_display())
        self.assertEqual(shown["targetType"], row.target_type)

    def test_the_stored_row_keeps_the_name_and_the_reason_for_support(self):
        row = self._support_row()
        self._team_rows()

        stored = SecurityEvent.objects.get(event_id=row.event_id)

        self.assertEqual(stored.actor_label, f"operator:{OPERATOR}")
        self.assertEqual(stored.metadata["reason"], REASON)
        self.assertEqual(stored.metadata["operator"], OPERATOR)

    def test_every_kind_of_support_row_is_covered_not_one_action(self):
        rows = [
            self._support_row(SecurityAction.OPERATOR_TEAM_KEYS_REVOKED),
            self._support_row(SecurityAction.OPERATOR_TEAM_CONNECTIONS_REVOKED),
            self._support_row(SecurityAction.OPERATOR_TEAM_RESET),
        ]

        shown = self._team_rows()

        for row in rows:
            self.assertEqual(shown[row.event_id]["actorLabel"], "", row.action)
            self.assertEqual(shown[row.event_id]["metadata"], {}, row.action)

    def test_a_row_of_any_other_source_keeps_its_label_and_metadata(self):
        removed = record_security_event(
            SecurityAction.MEMBER_REMOVED,
            actor=self.user,
            team_id=self.team.team_id,
            target_type="user",
            target_id=str(self.user2.pk),
            metadata={"via": "removed", "scope": "team", "reason": "kept as is"},
        )
        deleted = record_security_event(
            SecurityAction.MCP_DESTRUCTIVE,
            actor=self.user,
            team_id=self.team.team_id,
            target_type="api_key",
            target_id="k1",
            metadata={"tool": "delete_task", "outcome": "refused"},
        )

        shown = self._team_rows()

        self.assertEqual(shown[removed.event_id]["metadata"]["via"], "removed")
        self.assertEqual(shown[removed.event_id]["metadata"]["reason"], "kept as is")
        self.assertNotEqual(shown[removed.event_id]["actorLabel"], "")
        self.assertEqual(
            shown[deleted.event_id]["metadata"], {"tool": "delete_task", "outcome": "refused"}
        )

    def test_a_label_that_merely_looks_like_support_is_not_stripped(self):
        """It is the row's SOURCE that says support acted, not what the label looks like: a
        failed sign-in's label is whatever the attacker typed."""
        typed = record_security_event(
            SecurityAction.SIGNIN_FAILED,
            actor_label="operator:someone",
            team_id=self.team.team_id,
            metadata={"reason": "typed by a stranger"},
        )

        shown = self._team_rows()

        self.assertEqual(shown[typed.event_id]["actorLabel"], "operator:someone")
        self.assertEqual(shown[typed.event_id]["metadata"], {"reason": "typed by a stranger"})

    def test_the_paging_still_walks_every_row_once(self):
        support = [self._support_row() for _ in range(3)]
        other = [
            record_security_event(
                SecurityAction.MEMBER_ADDED, actor=self.user, team_id=self.team.team_id
            )
            for _ in range(2)
        ]

        seen, before = [], None
        for _ in range(10):
            params = {"team_id": str(self.team.team_id), "limit": 2}
            if before is not None:
                params["before"] = before
            res = self.client.get(TEAM_URL, params)
            self.assertEqual(res.status_code, 200)
            seen += [e["id"] for e in res.data["events"]]
            before = res.data["nextBefore"]
            if before is None:
                break

        for row in support + other:
            self.assertEqual(seen.count(row.event_id), 1)

    # ── the list of the person it was done to ─────────────────────────

    def test_the_person_is_not_told_who_at_support_reset_their_two_step_or_why(self):
        """A row with no team that targets a person is in THEIR log (`_own_events`)."""
        row = self._support_row(
            SecurityAction.OPERATOR_MFA_RESET,
            team_id=None,
            target_type="user",
            target_id=str(self.user.pk),
        )

        shown = self._own_rows()[row.event_id]

        self.assertEqual(shown["actorLabel"], "")
        self.assertEqual(shown["metadata"], {})
        self.assertEqual(shown["source"], SecuritySource.OPERATOR)
        self.assertNotIn(OPERATOR, repr(shown))
        self.assertNotIn(REASON, repr(shown))

    def test_a_row_of_mine_from_another_source_is_unchanged(self):
        mine = record_security_event(
            SecurityAction.SIGNIN_SUCCEEDED, actor=self.user, metadata={"method": "password"}
        )

        shown = self._own_rows()[mine.event_id]

        self.assertEqual(shown["metadata"], {"method": "password"})
        self.assertNotEqual(shown["actorLabel"], "")

    def test_support_commands_with_no_person_or_team_reach_neither_list(self):
        """`ops.command` rows (a command run at a shell) name a command, not a person or a
        team, so neither list can return them. Pinned so that stays true."""
        row = self._support_row(
            SecurityAction.OPS_COMMAND,
            team_id=None,
            target_type="command",
            target_id="operator_cutoff",
        )

        self.assertNotIn(row.event_id, self._team_rows())
        self.assertNotIn(row.event_id, self._own_rows())
