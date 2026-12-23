"""MIP-3479: an owner with no membership row stays a member when ownership moves away from them,
exactly as an owner who has a row does."""

from datetime import timedelta
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.test import TestCase
from django.utils import timezone
from rest_framework.test import APIClient

from origin.models.common.inbox_models import InboxItems
from origin.models.common.team_models import TeamMaster, TeamMembers
from origin.services.member_roles import EDITOR, VIEWER
from origin.services.ownership_claim import CLAIM_RESPONSE_DAYS

User = get_user_model()

PROFILE_URL = "/api/v2/team/profile/"
REQUEST_URL = "/api/v2/team/ownership-claim/request/"
RESPOND_URL = "/api/v2/team/ownership-claim/respond/"
FINALIZE_URL = "/api/v2/team/ownership-claim/finalize/"


def make_user(name):
    return User.objects.create_user(username=name, email=f"{name}@test.com", password="testpass123")


class OutgoingOwnerTestCase(TestCase):
    """`owner` owns the team and has NO `TeamMembers` row; `editor` is a member."""

    def setUp(self):
        cache.clear()
        self.owner = make_user("owner")
        self.editor = make_user("editor")
        self.team = TeamMaster.objects.create(team_name="Acme", owner=self.owner)
        TeamMembers.objects.create(
            team_id=self.team.team_id, attendee_id=self.editor.id, member_role=EDITOR
        )
        self.client = APIClient()

    def as_(self, user):
        self.client.force_authenticate(user=user)
        return self.client

    def rows(self, user):
        return list(
            TeamMembers.objects.filter(team_id=self.team.team_id, attendee_id=user.id).values_list(
                "member_role", "is_deleted"
            )
        )

    def transfer(self, frm, to):
        return self.as_(frm).put(
            PROFILE_URL,
            {"team_id": str(self.team.team_id), "owner_id": str(to.id)},
            format="json",
        )

    def approve_claim(self):
        item_id = self.file_claim()
        return self.as_(self.owner).post(
            RESPOND_URL, {"item_id": item_id, "decision": "approve"}, format="json"
        )

    def file_claim(self):
        res = self.as_(self.editor).post(
            REQUEST_URL, {"team_id": str(self.team.team_id)}, format="json"
        )
        self.assertEqual(res.status_code, 201, res.content)
        return res.json()["itemId"]

    def finalize_claim(self, item_id):
        later = timezone.now() + timedelta(days=CLAIM_RESPONSE_DAYS + 1)
        with patch("origin.views.common.ownership_claim_views.timezone.now", return_value=later):
            return self.as_(self.editor).post(FINALIZE_URL, {"item_id": item_id}, format="json")

    def assert_owner_moved(self):
        self.team.refresh_from_db()
        self.assertEqual(self.team.owner_id, self.editor.id)


class TestOwnerHandsTheTeamOver(OutgoingOwnerTestCase):
    def test_old_owner_becomes_a_member_like_one_with_a_row(self):
        self.assertEqual(self.transfer(self.owner, self.editor).status_code, 200)
        self.assert_owner_moved()
        # The role an owner's own row carries, which this path never changes.
        self.assertEqual(self.rows(self.owner), [(VIEWER, False)])

    def test_soft_deleted_row_is_brought_back(self):
        TeamMembers.objects.create(
            team_id=self.team.team_id, attendee_id=self.owner.id, is_deleted=True
        )
        self.assertEqual(self.transfer(self.owner, self.editor).status_code, 200)
        self.assertEqual(self.rows(self.owner), [(VIEWER, False)])

    def test_a_live_row_is_left_as_it_is(self):
        TeamMembers.objects.create(
            team_id=self.team.team_id, attendee_id=self.owner.id, member_role=EDITOR
        )
        self.assertEqual(self.transfer(self.owner, self.editor).status_code, 200)
        self.assertEqual(self.rows(self.owner), [(EDITOR, False)])

    def test_repeating_the_transfer_leaves_one_row_each(self):
        self.assertEqual(self.transfer(self.owner, self.editor).status_code, 200)
        self.assertEqual(self.transfer(self.owner, self.editor).status_code, 403)
        self.assertEqual(self.transfer(self.editor, self.owner).status_code, 200)
        self.assertEqual(self.transfer(self.owner, self.editor).status_code, 200)
        self.assertEqual(self.rows(self.owner), [(VIEWER, False)])
        self.assertEqual(self.rows(self.editor), [(EDITOR, False)])

    def test_a_rename_writes_no_row(self):
        res = self.as_(self.owner).put(
            PROFILE_URL, {"team_id": str(self.team.team_id), "team_name": "Acme 2"}, format="json"
        )
        self.assertEqual(res.status_code, 200)
        self.assertEqual(self.rows(self.owner), [])

    def test_a_refused_transfer_writes_no_row(self):
        outsider = make_user("outsider")
        self.assertEqual(self.transfer(self.owner, outsider).status_code, 400)
        self.assertEqual(self.rows(self.owner), [])


class TestOwnerApprovesAClaim(OutgoingOwnerTestCase):
    def test_old_owner_becomes_an_editor_like_one_with_a_row(self):
        self.assertEqual(self.approve_claim().status_code, 200)
        self.assert_owner_moved()
        self.assertEqual(self.rows(self.owner), [(EDITOR, False)])

    def test_soft_deleted_row_is_brought_back_as_editor(self):
        TeamMembers.objects.create(
            team_id=self.team.team_id, attendee_id=self.owner.id, is_deleted=True
        )
        self.assertEqual(self.approve_claim().status_code, 200)
        self.assertEqual(self.rows(self.owner), [(EDITOR, False)])


class TestClaimTheOwnerNeverAnswered(OutgoingOwnerTestCase):
    def test_old_owner_becomes_an_editor_like_one_with_a_row(self):
        item_id = self.file_claim()
        self.assertEqual(self.finalize_claim(item_id).status_code, 200)
        self.assert_owner_moved()
        self.assertEqual(self.rows(self.owner), [(EDITOR, False)])

    def test_repeating_the_finalize_writes_nothing_more(self):
        item_id = self.file_claim()
        self.assertEqual(self.finalize_claim(item_id).status_code, 200)
        self.assertEqual(self.finalize_claim(item_id).status_code, 404)
        self.assertEqual(self.rows(self.owner), [(EDITOR, False)])
        self.assertEqual(InboxItems.objects.filter(item_id=item_id).count(), 1)

    def _finalize_against(self, **account):
        item_id = self.file_claim()
        User.objects.filter(pk=self.owner.pk).update(**account)
        self.assertEqual(self.finalize_claim(item_id).status_code, 200)
        self.assert_owner_moved()

    def test_a_deleted_account_gets_no_row(self):
        self._finalize_against(is_deleted=True, is_active=False)
        self.assertEqual(self.rows(self.owner), [])

    def test_a_deactivated_account_gets_no_row(self):
        self._finalize_against(is_active=False)
        self.assertEqual(self.rows(self.owner), [])

    def test_a_deactivated_account_keeps_its_soft_deleted_row_as_it_was(self):
        TeamMembers.objects.create(
            team_id=self.team.team_id, attendee_id=self.owner.id, is_deleted=True
        )
        self._finalize_against(is_active=False)
        self.assertEqual(self.rows(self.owner), [(VIEWER, True)])

    def test_a_system_account_gets_no_row(self):
        self._finalize_against(is_system_user=True)
        self.assertEqual(self.rows(self.owner), [])


class TestSeats(OutgoingOwnerTestCase):
    def test_the_seat_count_is_synced_for_the_new_row(self):
        with patch("origin.services.stripe_billing.sync_team_subscription_quantity") as sync:
            with self.captureOnCommitCallbacks(execute=True):
                self.assertEqual(self.transfer(self.owner, self.editor).status_code, 200)
        sync.assert_called_with(self.team.team_id)
