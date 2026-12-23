"""An approval checks its request again, under a row lock, when it writes (MIP-3443).

Each test answers the request between the view's first "still pending" check and its write, by
wrapping a helper that runs in between, and expects the write to be refused.
"""

from __future__ import annotations

from unittest import mock

from django.contrib.auth import get_user_model
from django.db import connection
from django.test.utils import CaptureQueriesContext

from origin.models.chat.unified_models import Channel, ChannelKind, ChannelMember
from origin.models.common.inbox_models import InboxItems
from origin.models.common.team_models import (
    ExternalGrant,
    ShareStatus,
    TeamConnection,
    TeamMaster,
    TeamMembers,
)
from origin.models.note.common_note_models import NoteFolderPermission
from origin.models.note.personal_note_models import PersonalNoteFolder, PersonalNoteMaster
from origin.models.project.prj_models import ProjectMaster, ProjectMembers
from origin.services import external_grants, team_connection, team_membership
from origin.tests.test_base import BaseAPITestCase
from origin.views.common import inbox_views, team_views
from origin.views.project import prj_views
from origin.views.utils.note_role import ROLE_OWNER

User = get_user_model()

INBOX = "/api/v2/inbox/"
GM_APPROVE = "/api/v2/gm/join/fromInbox/"
NOTE_APPROVE = "/api/v2/note/role/fromInbox/"
TEAM_APPROVE = "/api/v2/team/join/fromInbox/"
PROJECT_APPROVE = "/api/v2/project/join/fromInbox/"


class Base(BaseAPITestCase):
    """`user` owns the team, the project, the group chat and the team folder."""

    def setUp(self):
        super().setUp()
        self.newcomer = User.objects.create_user(
            username="newcomer", email="newcomer@example.com", password="pw123456!"
        )
        self.gm = Channel.objects.create(
            team=self.team, kind=ChannelKind.GM, title="Crew", is_private=True, owner=self.user
        )
        ChannelMember.objects.create(channel=self.gm, user=self.user, role="owner")
        self.folder = PersonalNoteFolder.objects.create(
            team=self.team,
            owner=self.user,
            name="Private",
            scope=PersonalNoteFolder.SCOPE_TEAM,
            visibility=PersonalNoteFolder.VISIBILITY_PRIVATE,
        )
        NoteFolderPermission.objects.create(
            team=self.team, folder=self.folder, user=self.user, role_id=ROLE_OWNER
        )
        self.note = PersonalNoteMaster.objects.create(
            team=self.team, owner=self.user, title="Plan", body=[], folder_id=self.folder.folder_id
        )
        self.project = ProjectMaster.objects.create(
            team=self.team, project_name="Apollo", owner=self.user
        )

    def _request(self, item_type, sender, **optionals):
        return InboxItems.objects.create(
            team=self.team,
            sender=sender,
            receiver=self.user,
            item_type=item_type,
            item_body=[],
            item_optionals=optionals or None,
        )

    def _team_request(self):
        return self._request(1, self.newcomer)

    def _project_request(self):
        return self._request(2, self.user2, project_id=self.project.project_id)

    def _gm_request(self):
        return self._request(3, self.user2, gm_id=str(self.gm.id), gm_name="Crew")

    def _note_request(self):
        return self._request(4, self.user2, note_type=1, note_id=self.note.note_id)

    def _approve(self, url, item):
        self.authenticate(self.user)
        return self.client.post(url, {"item_id": item.item_id}, format="json")

    def _put(self, item, **body):
        self.authenticate(self.user)
        return self.client.put(
            INBOX,
            {"team_id": str(self.team.team_id), "item_id": item.item_id, **body},
            format="json",
        )

    def _status(self, item):
        item.refresh_from_db()
        return item.request_status

    def _paths(self):
        """(name, url, view module, make the request, has the requester got access)."""
        return [
            (
                "team",
                TEAM_APPROVE,
                team_views,
                self._team_request,
                lambda: TeamMembers.objects.filter(
                    team=self.team, attendee=self.newcomer, is_deleted=False
                ).exists(),
            ),
            (
                "project",
                PROJECT_APPROVE,
                prj_views,
                self._project_request,
                lambda: ProjectMembers.objects.filter(
                    project=self.project, attendee=self.user2
                ).exists(),
            ),
            (
                "group chat",
                GM_APPROVE,
                inbox_views,
                self._gm_request,
                lambda: ChannelMember.objects.filter(
                    channel=self.gm, user=self.user2, is_deleted=False
                ).exists(),
            ),
            (
                "note",
                NOTE_APPROVE,
                inbox_views,
                self._note_request,
                lambda: NoteFolderPermission.objects.filter(
                    folder=self.folder, user=self.user2
                ).exists(),
            ),
        ]


class ApprovalRechecksTests(Base):
    def test_a_request_answered_before_the_write_grants_nothing(self):
        for name, url, module, make, has_access in self._paths():
            with self.subTest(name):
                item = make()
                first_check = module.is_still_open

                def answered_meanwhile(row, first_check=first_check):
                    was_open = first_check(row)
                    InboxItems.objects.filter(pk=row.pk).update(request_status="rejected")
                    return was_open

                with mock.patch.object(module, "is_still_open", side_effect=answered_meanwhile):
                    res = self._approve(url, item)

                self.assertEqual(res.status_code, 409, res.data)
                self.assertFalse(has_access())
                self.assertEqual(self._status(item), "rejected")

    def test_an_approval_locks_the_request_and_marks_it_approved(self):
        for name, url, _module, make, has_access in self._paths():
            with self.subTest(name):
                item = make()

                with CaptureQueriesContext(connection) as queries:
                    res = self._approve(url, item)

                self.assertEqual(res.status_code, 201, res.data)
                self.assertTrue(has_access())
                self.assertEqual(self._status(item), "approved")
                self.assertTrue(
                    any(
                        "inboxitems" in q["sql"] and "FOR UPDATE" in q["sql"]
                        for q in queries.captured_queries
                    )
                )

    def test_a_request_deleted_before_the_write_grants_nothing(self):
        for name, url, module, make, has_access in self._paths():
            with self.subTest(name):
                item = make()
                first_check = module.is_still_open

                def deleted_meanwhile(row, first_check=first_check):
                    was_open = first_check(row)
                    if row is not None:  # None: the second look, at a row that has gone
                        InboxItems.objects.filter(pk=row.pk).delete()
                    return was_open

                with mock.patch.object(module, "is_still_open", side_effect=deleted_meanwhile):
                    res = self._approve(url, item)

                self.assertEqual(res.status_code, 409, res.data)
                self.assertFalse(has_access())


class AnswerOnceTests(Base):
    def test_an_answered_request_keeps_its_answer(self):
        for first, second in (
            ("approved", "rejected"),
            ("approved", "pending"),
            ("rejected", "approved"),
            ("rejected", "pending"),
        ):
            with self.subTest(f"{first} then {second}"):
                item = self._team_request()
                self.assertEqual(self._put(item, request_status=first).status_code, 200)

                res = self._put(item, request_status=second, is_read=True)

                self.assertEqual(res.status_code, 409, res.data)
                self.assertEqual(self._status(item), first)

    def test_the_same_answer_again_and_marking_read_are_accepted(self):
        item = self._team_request()
        self.assertEqual(self._approve(TEAM_APPROVE, item).status_code, 201)

        # genos-sockets sends this after the approval call.
        res = self._put(item, request_status="approved", is_read=True)
        self.assertEqual(res.status_code, 200, res.data)
        self.assertEqual(self._put(item, is_read=False).status_code, 200)
        self.assertEqual(self._status(item), "approved")

    def test_a_put_reads_the_row_under_a_lock(self):
        item = self._team_request()

        with CaptureQueriesContext(connection) as queries:
            self._put(item, is_read=True)

        self.assertTrue(
            any(
                "inboxitems" in q["sql"] and "FOR UPDATE" in q["sql"]
                for q in queries.captured_queries
            )
        )


class DepartureOrderTests(Base):
    def test_a_departure_closes_requests_before_it_takes_access_away(self):
        item = self._gm_request()
        seen = []
        drop = team_membership.drop_in_team_access

        def record(*args):
            seen.append(self._status(item))
            drop(*args)

        with mock.patch.object(team_membership, "drop_in_team_access", side_effect=record):
            team_membership.remove_team_member(self.team.team_id, self.user2.id)

        self.assertEqual(seen, ["rejected"])


class CrossTeamAnswerTests(Base):
    def setUp(self):
        super().setUp()
        self.guest_owner = User.objects.create_user(
            username="guestowner", email="guestowner@example.com", password="pw123456!"
        )
        self.guest_team = TeamMaster.objects.create(
            team_name="Guest Team", team_email="guest@example.com", owner=self.guest_owner
        )
        TeamMembers.objects.create(team=self.guest_team, attendee=self.guest_owner)

    def _connection(self):
        lo, hi = team_connection.normalize_team_pair(self.team.team_id, self.guest_team.team_id)
        return TeamConnection.objects.create(
            team_lo_id=lo,
            team_hi_id=hi,
            requested_by_team=self.team,
            status=ShareStatus.PENDING,
        )

    def _grant(self):
        link = self._connection()
        link.status = ShareStatus.ACTIVE
        link.save()
        return ExternalGrant.objects.create(
            connection=link,
            owner_team=self.team,
            guest_team=self.guest_team,
            object_type="project",
            object_id=str(self.project.project_id),
            status=ShareStatus.PENDING,
        )

    def _withdrawn_meanwhile(self, module, row):
        check = module._manager_or_raise

        def side_effect(*args):
            type(row).objects.filter(pk=row.pk).update(status=ShareStatus.REVOKED)
            return check(*args)

        return mock.patch.object(module, "_manager_or_raise", side_effect=side_effect)

    def test_a_connection_answered_before_the_write_stays_as_it_was(self):
        row = self._connection()

        with self._withdrawn_meanwhile(team_connection, row):
            with self.assertRaises(team_connection.TeamConnectionError):
                team_connection.respond_to_connection(row, self.guest_owner, accept=True)

        row.refresh_from_db()
        self.assertEqual(row.status, ShareStatus.REVOKED)

    def test_a_share_answered_before_the_write_admits_nobody(self):
        grant = self._grant()

        with self._withdrawn_meanwhile(external_grants, grant):
            with self.assertRaises(external_grants.ExternalGrantError):
                external_grants.respond_to_grant(grant, self.guest_owner, accept=True)

        grant.refresh_from_db()
        self.assertEqual(grant.status, ShareStatus.REVOKED)
        self.assertFalse(
            ProjectMembers.objects.filter(project=self.project, attendee=self.guest_owner).exists()
        )

    def test_revoking_a_share_locks_it_first(self):
        grant = self._grant()

        with CaptureQueriesContext(connection) as queries:
            external_grants.revoke_grant(grant)

        first = next(q["sql"] for q in queries.captured_queries if "externalgrant" in q["sql"])
        self.assertIn("FOR UPDATE", first)
