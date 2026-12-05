"""An invite does not outlast its sender's membership (MIP-2845)."""

from django.contrib.auth import get_user_model

from origin.models.common.team_models import TeamMembers
from origin.services.account_deletion import delete_account
from origin.tests.test_departure_revokes_invites import LEAVE_TEAM, Base

User = get_user_model()
REVOKE_URL = "/api/v2/team/invite/revoke/"


class SentInvitesTests(Base):
    def _sent_by_user2(self, email="newhire@example.com"):
        invite, raw = self._invite(email)
        invite.invited_by = self.user2
        invite.save(update_fields=["invited_by"])
        return invite, raw

    def _status(self, invite):
        invite.refresh_from_db()
        return invite.status

    def _revoke(self, invite):
        return self.client.post(
            REVOKE_URL,
            {"team_id": str(self.team.team_id), "invite_id": str(invite.id)},
            format="json",
        )

    def test_a_removal_revokes_what_they_sent_and_nothing_else(self):
        sent, raw = self._sent_by_user2()
        others, _ = self._invite("bystander@example.com")
        self.assertEqual(self._remove_user2().status_code, 200)
        self.assertEqual(self._status(sent), "revoked")
        self.assertEqual(self._status(others), "pending")
        hire = User.objects.create_user(
            username="hire", email="newhire@example.com", password="x-Passw0rd!"
        )
        res = self._accept(hire, raw)
        self.assertEqual((res.status_code, res.data.get("detail")), (400, "invalid"))

    def test_leaving_revokes_them_too(self):
        sent, _ = self._sent_by_user2()
        self.authenticate(self.user2)
        res = self.client.post(
            LEAVE_TEAM,
            {"team_id": str(self.team.team_id), "attendee_id": str(self.user2.id)},
            format="json",
        )
        self.assertEqual(res.status_code, 200, res.data)
        self.assertEqual(self._status(sent), "revoked")

    def test_deleting_the_account_revokes_them_too(self):
        sent, _ = self._sent_by_user2()
        delete_account(self.user2)
        self.assertEqual(self._status(sent), "revoked")

    def test_a_sender_who_is_a_member_can_still_revoke(self):
        sent, _ = self._sent_by_user2()
        self.authenticate(self.user2)
        self.assertEqual(self._revoke(sent).status_code, 200)

    def test_a_sender_who_is_gone_cannot_revoke(self):
        # Pending from before departures revoked them.
        sent, _ = self._sent_by_user2()
        TeamMembers.objects.filter(team=self.team, attendee=self.user2).update(is_deleted=True)
        self.authenticate(self.user2)
        self.assertEqual(self._revoke(sent).status_code, 404)
        self.assertEqual(self._status(sent), "pending")
