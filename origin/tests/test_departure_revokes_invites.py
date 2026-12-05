"""An invite still pending when someone leaves the team stops working (MIP-2830).

Before: `remove_team_member` never touched `TeamInvite`, and `accept_invite` checks the invite, not
the person, so an older pending token brought a removed member back (reproduced: remove, then
accept the old token, 200). Now a removal or a leave revokes the team's pending invites to that
address, team and guest ones; an invite sent after the departure still works.
"""

from __future__ import annotations

import hashlib
import secrets
from datetime import timedelta

from django.contrib.auth import get_user_model
from django.utils import timezone

from origin.models.common.invite_models import TeamInvite
from origin.models.common.team_models import TeamMaster, TeamMembers
from origin.models.project.prj_models import ProjectMaster, ProjectMembers
from origin.services.member_roles import GUEST
from origin.services.team_membership import remove_team_member, revoke_pending_invites_to
from origin.tests.test_base import BaseAPITestCase

User = get_user_model()

ACCEPT_URL = "/api/v2/team/invite/accept/"
REMOVE_TEAM = "/api/v2/team/member/remove/"
LEAVE_TEAM = "/api/v2/team/leave/"


class Base(BaseAPITestCase):
    def _invite(self, email, *, team=None, project=None):
        raw = secrets.token_urlsafe(32)
        invite = TeamInvite.objects.create(
            team=team or self.team,
            invited_email=email.lower(),
            invited_by=self.user,
            token_hash=hashlib.sha256(raw.encode()).hexdigest(),
            expires_at=timezone.now() + timedelta(days=7),
            member_role=GUEST if project else "viewer",
            project=project,
        )
        return invite, raw

    def _accept(self, user, raw):
        self.authenticate(user)
        return self.client.post(ACCEPT_URL, {"token": raw}, format="json")

    def _remove_user2(self):
        self.authenticate(self.user)
        return self.client.post(
            REMOVE_TEAM,
            {"team_id": str(self.team.team_id), "user_id": str(self.user2.id)},
            format="json",
        )


class DepartureRevokesInvitesTests(Base):
    def test_an_older_team_invite_does_not_bring_a_removed_member_back(self):
        invite, raw = self._invite(self.user2.email)
        self.assertEqual(self._remove_user2().status_code, 200)

        res = self._accept(self.user2, raw)

        self.assertEqual(res.status_code, 400, res.data)
        self.assertEqual(res.data.get("detail"), "invalid", res.data)
        self.assertTrue(TeamMembers.objects.get(team=self.team, attendee=self.user2).is_deleted)
        invite.refresh_from_db()
        self.assertEqual(invite.status, "revoked")

    def test_an_older_guest_invite_does_not_bring_them_back_either(self):
        project = ProjectMaster.objects.create(team=self.team, project_name="P", owner=self.user)
        _, raw = self._invite(self.user2.email, project=project)
        self._remove_user2()

        self._accept(self.user2, raw)

        self.assertFalse(
            ProjectMembers.objects.filter(project=project, attendee=self.user2).exists()
        )

    def test_leaving_revokes_them_too(self):
        invite, _ = self._invite(self.user2.email)
        self.authenticate(self.user2)
        res = self.client.post(
            LEAVE_TEAM,
            {"team_id": str(self.team.team_id), "attendee_id": str(self.user2.id)},
            format="json",
        )
        self.assertEqual(res.status_code, 200, res.data)
        invite.refresh_from_db()
        self.assertEqual(invite.status, "revoked")

    def test_an_invite_sent_after_the_removal_works(self):
        self._remove_user2()
        _, raw = self._invite(self.user2.email)

        res = self._accept(self.user2, raw)

        self.assertEqual(res.status_code, 200, res.data)
        self.assertFalse(TeamMembers.objects.get(team=self.team, attendee=self.user2).is_deleted)

    def test_matching_ignores_case(self):
        invite, _ = self._invite(self.user2.email.upper())
        remove_team_member(self.team.team_id, self.user2.id)
        invite.refresh_from_db()
        self.assertEqual(invite.status, "revoked")

    def test_other_peoples_invites_and_other_teams_are_untouched(self):
        mine, _ = self._invite("newhire@example.com")
        other_team = TeamMaster.objects.create(
            team_name="Other", team_email="o@example.com", owner=self.user
        )
        elsewhere, _ = self._invite(self.user2.email, team=other_team)
        accepted, _ = self._invite(self.user2.email)
        TeamInvite.objects.filter(pk=accepted.pk).update(status="accepted")

        self.assertEqual(revoke_pending_invites_to(self.team.team_id, self.user2.id), 0)
        for invite, expected in ((mine, "pending"), (elsewhere, "pending"), (accepted, "accepted")):
            invite.refresh_from_db()
            self.assertEqual(invite.status, expected)
