"""A cross-team write holds its share, connection and member rows locked (MIP-3459).

Most tests run a second action on its own database connection between a writer's check and its
write. A writer that holds the lock makes the second action wait until it has committed, so the
second action always has the last word on what is left.
"""

from __future__ import annotations

import threading
from unittest import mock

from django.contrib.auth import get_user_model
from django.db import connection, connections
from django.test.utils import CaptureQueriesContext

from origin.models.chat.unified_models import Channel, ChannelKind, ChannelMember
from origin.models.common.team_models import (
    ExternalGrant,
    ShareStatus,
    TeamConnection,
    TeamMaster,
    TeamMembers,
)
from origin.models.project.prj_models import ProjectMaster, ProjectMembers
from origin.services import external_grants, team_connection
from origin.services.channel_delete import HARD, delete_group_chat
from origin.services.member_roles import EDITOR, VIEWER
from origin.services.team_membership import remove_team_member
from origin.tests.transaction_support import CheapFlushTransactionTestCase
from origin.views.chat import channel_views

User = get_user_model()

# How long the second action is given to finish while the first one is paused. One that has to
# wait for a lock does not finish in this time and is collected afterwards.
PAUSE_SECONDS = 1.5


class Base(CheapFlushTransactionTestCase):
    def setUp(self):
        self.a_owner = self._user("a_owner")
        self.team_a = TeamMaster.objects.create(
            team_name="Host", team_email="host@example.com", owner=self.a_owner
        )
        TeamMembers.objects.create(team=self.team_a, attendee=self.a_owner)

        self.b_owner = self._user("b_owner")
        self.team_b = TeamMaster.objects.create(
            team_name="Guest", team_email="guest@example.com", owner=self.b_owner
        )
        TeamMembers.objects.create(team=self.team_b, attendee=self.b_owner)
        self.b_editor = self._member(self.team_b, "b_editor", EDITOR)
        self.b_viewer = self._member(self.team_b, "b_viewer", VIEWER)

        self.project = ProjectMaster.objects.create(
            team=self.team_a,
            project_name="Host Project",
            owner=self.a_owner,
            project_system_user=self.a_owner,
        )

    def _user(self, name):
        return User.objects.create_user(
            username=name, email=f"{name}@example.com", password="pass12345"
        )

    def _member(self, team, name, role):
        user = self._user(name)
        TeamMembers.objects.create(team=team, attendee=user, member_role=role)
        return user

    def _connect(self, accepted=True):
        link = team_connection.request_connection(
            self.team_a.team_id, self.team_b.team_id, self.a_owner
        )
        if accepted:
            team_connection.respond_to_connection(link, self.b_owner, accept=True)
        return TeamConnection.objects.get(pk=link.pk)

    def _offer(self, object_type="project", object_id=None, ceiling=EDITOR):
        return external_grants.offer_grant(
            owner_team_id=self.team_a.team_id,
            guest_team_id=self.team_b.team_id,
            object_type=object_type,
            object_id=object_id or self.project.project_id,
            role_ceiling=ceiling,
            actor=self.a_owner,
        )

    def _active(self, ceiling=EDITOR):
        """A live project share that only the guest owner has walked into."""
        self._connect()
        grant = self._offer(ceiling=ceiling)
        return external_grants.respond_to_grant(grant, self.b_owner, accept=True)

    def _fresh(self, grant):
        return ExternalGrant.objects.get(pk=grant.pk)

    def _on_project(self, user) -> bool:
        return ProjectMembers.objects.filter(project=self.project, attendee=user).exists()

    def during(self, target, name, action, call=1):
        """Run `action` on another connection just before the `call`th call of `target.name`."""
        real = getattr(target, name)
        started = []
        errors = []
        calls = []

        def run():
            try:
                action()
            except Exception as exc:  # noqa: BLE001 - asserted on by the test
                errors.append(exc)
            finally:
                connections.close_all()

        def wrapper(*args, **kwargs):
            calls.append(1)
            if not started and len(calls) == call:
                thread = threading.Thread(target=run)
                started.append(thread)
                thread.start()
                thread.join(PAUSE_SECONDS)
            return real(*args, **kwargs)

        class Hook:
            def __enter__(hook):
                hook.patch = mock.patch.object(target, name, wrapper)
                hook.patch.start()
                return errors

            def __exit__(hook, *exc_info):
                hook.patch.stop()
                for thread in started:
                    thread.join(30)
                    self.assertFalse(thread.is_alive(), "the second action never finished")
                self.assertTrue(started, "the hooked call was never made")

        return Hook()


class ParticipantWritesTests(Base):
    def test_adding_while_the_share_is_revoked_leaves_no_row(self):
        grant = self._active()

        with self.during(
            external_grants,
            "_write_participant",
            lambda: external_grants.revoke_grant(self._fresh(grant), self.a_owner),
        ) as errors:
            external_grants.add_external_participants(grant, [self.b_viewer.id], self.b_owner)

        self.assertEqual(errors, [])
        self.assertEqual(self._fresh(grant).status, ShareStatus.REVOKED)
        self.assertFalse(self._on_project(self.b_viewer))

    def test_adding_to_a_share_revoked_after_it_was_read_is_refused(self):
        grant = self._active()
        external_grants.revoke_grant(self._fresh(grant), self.a_owner)

        with self.assertRaisesMessage(external_grants.ExternalGrantError, "not_active"):
            external_grants.add_external_participants(grant, [self.b_viewer.id], self.b_owner)

        self.assertFalse(self._on_project(self.b_viewer))

    def test_raising_the_ceiling_while_the_share_is_revoked_leaves_no_row(self):
        grant = self._active(ceiling=VIEWER)

        with self.during(
            external_grants,
            "_raise_participant",
            lambda: external_grants.revoke_grant(self._fresh(grant), self.a_owner),
        ) as errors:
            external_grants.set_role_ceiling(grant, EDITOR, self.a_owner)

        self.assertEqual(errors, [])
        self.assertFalse(self._on_project(self.b_owner))

    def test_raising_the_ceiling_does_not_bring_back_a_person_removed_meanwhile(self):
        grant = self._active(ceiling=VIEWER)

        with self.during(
            external_grants,
            "_raise_participant",
            lambda: external_grants.remove_external_participants(
                self._fresh(grant), [self.b_owner.id], self.a_owner
            ),
        ) as errors:
            external_grants.set_role_ceiling(grant, EDITOR, self.a_owner)

        self.assertEqual(errors, [])
        self.assertFalse(self._on_project(self.b_owner))

    def test_raising_the_ceiling_of_a_revoked_share_writes_nothing(self):
        grant = self._active(ceiling=VIEWER)
        external_grants.revoke_grant(self._fresh(grant), self.a_owner)
        # A seat the person holds for another reason is not rewritten either.
        ProjectMembers.objects.create(
            team=self.team_a, project=self.project, attendee=self.b_viewer, member_role=VIEWER
        )

        external_grants.set_role_ceiling(grant, EDITOR, self.a_owner)

        self.assertEqual(ProjectMembers.objects.get(attendee=self.b_viewer).member_role, VIEWER)
        self.assertEqual(self._fresh(grant).status, ShareStatus.REVOKED)


class GuestTeamDepartureTests(Base):
    def test_a_person_removed_while_being_added_ends_with_no_row(self):
        grant = self._active()

        with self.during(
            external_grants,
            "_write_participant",
            lambda: remove_team_member(self.team_b.team_id, self.b_viewer.id),
        ) as errors:
            external_grants.add_external_participants(grant, [self.b_viewer.id], self.b_owner)

        self.assertEqual(errors, [])
        self.assertFalse(self._on_project(self.b_viewer))

    def test_a_person_removed_while_accepting_ends_with_no_row(self):
        self._connect()
        grant = self._offer()

        with self.during(
            external_grants,
            "_write_participant",
            lambda: remove_team_member(self.team_b.team_id, self.b_editor.id),
        ) as errors:
            external_grants.respond_to_grant(grant, self.b_editor, accept=True)

        self.assertEqual(errors, [])
        self.assertFalse(self._on_project(self.b_editor))

    def test_an_approver_removed_after_the_first_check_admits_nobody(self):
        self._connect()
        grant = self._offer()
        check = external_grants._manager_or_raise
        calls = []

        def check_then_remove(*args):
            check(*args)
            if not calls:
                calls.append(1)
                remove_team_member(self.team_b.team_id, self.b_editor.id)

        with mock.patch.object(external_grants, "_manager_or_raise", check_then_remove):
            with self.assertRaisesMessage(external_grants.ExternalGrantError, "not_a_manager"):
                external_grants.respond_to_grant(grant, self.b_editor, accept=True)

        self.assertEqual(self._fresh(grant).status, ShareStatus.PENDING)
        self.assertFalse(self._on_project(self.b_editor))


class OfferAndConnectionTests(Base):
    def test_offering_again_does_not_undo_an_acceptance_made_meanwhile(self):
        self._connect()
        grant = self._offer()

        with self.during(
            ExternalGrant,
            "save",
            lambda: external_grants.respond_to_grant(self._fresh(grant), self.b_owner, accept=True),
        ) as errors:
            self._offer()

        self.assertEqual(errors, [])
        self.assertEqual(self._fresh(grant).status, ShareStatus.ACTIVE)

    def test_requesting_again_does_not_undo_an_acceptance_made_meanwhile(self):
        link = self._connect(accepted=False)

        with self.during(
            TeamConnection,
            "save",
            lambda: team_connection.respond_to_connection(
                TeamConnection.objects.get(pk=link.pk), self.b_owner, accept=True
            ),
        ) as errors:
            team_connection.request_connection(
                self.team_a.team_id, self.team_b.team_id, self.a_owner
            )

        self.assertEqual(errors, [])
        self.assertEqual(TeamConnection.objects.get(pk=link.pk).status, ShareStatus.ACTIVE)

    def test_offering_after_the_connection_was_revoked_is_refused(self):
        link = self._connect()
        resolve = external_grants._resolve_object_team

        def revoke_then_resolve(*args):
            team_connection.revoke_connection(TeamConnection.objects.get(pk=link.pk), self.a_owner)
            return resolve(*args)

        with mock.patch.object(external_grants, "_resolve_object_team", revoke_then_resolve):
            with self.assertRaisesMessage(external_grants.ExternalGrantError, "not_connected"):
                self._offer()

        self.assertFalse(ExternalGrant.objects.exists())

    def test_revoking_the_connection_during_an_offer_revokes_the_offer_too(self):
        link = self._connect()

        with self.during(
            ExternalGrant,
            "save",
            lambda: team_connection.revoke_connection(
                TeamConnection.objects.get(pk=link.pk), self.a_owner
            ),
        ) as errors:
            self._offer()

        self.assertEqual(errors, [])
        self.assertEqual(ExternalGrant.objects.get().status, ShareStatus.REVOKED)

    def test_revoking_the_connection_during_an_acceptance_leaves_no_row(self):
        link = self._connect()
        grant = self._offer()

        with self.during(
            external_grants,
            "_write_participant",
            lambda: team_connection.revoke_connection(
                TeamConnection.objects.get(pk=link.pk), self.a_owner
            ),
        ) as errors:
            external_grants.respond_to_grant(grant, self.b_owner, accept=True)

        self.assertEqual(errors, [])
        self.assertEqual(self._fresh(grant).status, ShareStatus.REVOKED)
        self.assertFalse(self._on_project(self.b_owner))

    def test_a_share_of_a_revoked_connection_cannot_be_accepted(self):
        link = self._connect()
        grant = self._offer()
        TeamConnection.objects.filter(pk=link.pk).update(status=ShareStatus.REVOKED)

        with self.assertRaisesMessage(external_grants.ExternalGrantError, "not_connected"):
            external_grants.respond_to_grant(grant, self.b_owner, accept=True)

        self.assertFalse(self._on_project(self.b_owner))

    def test_revoking_a_connection_locks_it_before_its_shares(self):
        link = self._connect()
        external_grants.respond_to_grant(self._offer(), self.b_owner, accept=True)

        with CaptureQueriesContext(connection) as queries:
            team_connection.revoke_connection(link, self.a_owner)

        locked = [
            q["sql"]
            for q in queries.captured_queries
            if "FOR UPDATE" in q["sql"] or "FOR NO KEY UPDATE" in q["sql"]
        ]
        self.assertIn('"origin_teamconnection"', locked[0].split(" WHERE ")[0].lower())


class SharedChatAddTests(Base):
    def test_a_share_that_ends_during_an_add_leaves_no_row(self):
        chat = Channel.objects.create(
            team=self.team_a,
            kind=ChannelKind.GM,
            title="Joint",
            is_private=True,
            is_external=True,
            owner=self.a_owner,
        )
        ChannelMember.objects.create(channel=chat, user=self.a_owner, role="owner")
        self._connect()
        grant = self._offer(object_type="channel", object_id=chat.id)
        external_grants.respond_to_grant(grant, self.b_owner, accept=True)
        resolve = channel_views._users_in_team

        def resolve_then_revoke(*args):
            users = resolve(*args)
            external_grants.revoke_grant(self._fresh(grant), self.a_owner)
            return users

        from rest_framework.test import APIClient

        client = APIClient()
        client.force_authenticate(user=self.a_owner)  # host side: adds guests too
        with mock.patch.object(channel_views, "_users_in_team", resolve_then_revoke):
            response = client.post(
                f"/api/v3/channels/{chat.id}/members/",
                {"user_ids": [str(self.b_viewer.id)]},
                format="json",
            )

        self.assertGreaterEqual(response.status_code, 400)
        self.assertFalse(
            ChannelMember.objects.filter(
                channel=chat, user=self.b_viewer, is_deleted=False
            ).exists()
        )


class DepartureAndRevokeTogetherTests(Base):
    def test_a_seat_given_up_during_a_ceiling_raise_stays_given_up(self):
        grant = self._active(ceiling=VIEWER)

        with self.during(
            external_grants,
            "_raise_participant",
            lambda: ProjectMembers.objects.filter(attendee=self.b_owner).delete(),
        ) as errors:
            external_grants.set_role_ceiling(grant, EDITOR, self.a_owner)

        self.assertEqual(errors, [])
        self.assertFalse(self._on_project(self.b_owner))

    def test_the_host_team_can_close_while_a_guest_is_being_added(self):
        grant = self._active()

        with self.during(
            external_grants,
            "_write_participant",
            lambda: remove_team_member(self.team_a.team_id, self.a_owner.id),
        ) as errors:
            external_grants.add_external_participants(grant, [self.b_viewer.id], self.b_owner)

        self.assertEqual(errors, [])
        self.assertEqual(self._fresh(grant).status, ShareStatus.REVOKED)
        self.assertFalse(self._on_project(self.b_viewer))

    def test_a_connection_can_be_revoked_while_a_guest_member_is_removed(self):
        grant = self._active()
        other = ProjectMaster.objects.create(
            team=self.team_a,
            project_name="Second",
            owner=self.a_owner,
            project_system_user=self.a_owner,
        )
        second = self._offer(object_id=other.project_id)
        external_grants.respond_to_grant(second, self.b_owner, accept=True)
        for share in (grant, second):
            external_grants.add_external_participants(share, [self.b_viewer.id], self.b_owner)
        # Touch the first share so that the table's own order differs from its key order.
        first = min((grant, second), key=lambda g: g.pk)
        first.save(update_fields=["ts_updated_at"])

        with self.during(
            external_grants,
            "_remove_participant",
            lambda: remove_team_member(self.team_b.team_id, self.b_viewer.id),
            # Two people per share: by the third call one share's rows are already gone.
            call=3,
        ) as errors:
            team_connection.revoke_connection(grant.connection, self.a_owner)

        self.assertEqual(errors, [])
        self.assertFalse(ProjectMembers.objects.filter(attendee=self.b_viewer).exists())

    def test_the_side_that_may_answer_is_read_under_the_lock(self):
        link = self._connect(accepted=False)
        stale = TeamConnection.objects.get(pk=link.pk)
        # The other team asked in the meantime, so the guest may no longer approve.
        TeamConnection.objects.filter(pk=link.pk).update(requested_by_team=self.team_b)

        with self.assertRaisesMessage(team_connection.TeamConnectionError, "not_a_manager"):
            team_connection.respond_to_connection(stale, self.b_owner, accept=True)

        self.assertEqual(TeamConnection.objects.get(pk=link.pk).status, ShareStatus.PENDING)

    def test_a_share_of_a_closed_host_team_cannot_be_accepted(self):
        self._connect()
        grant = self._offer()
        TeamMaster.objects.filter(pk=self.team_a.pk).update(is_deleted=True)

        with self.assertRaisesMessage(external_grants.ExternalGrantError, "not_found"):
            external_grants.respond_to_grant(grant, self.b_owner, accept=True)

        self.assertFalse(self._on_project(self.b_owner))

    def test_nobody_is_added_to_a_share_of_a_closed_host_team(self):
        grant = self._active()
        TeamMaster.objects.filter(pk=self.team_a.pk).update(is_deleted=True)

        with self.assertRaisesMessage(external_grants.ExternalGrantError, "not_found"):
            external_grants.add_external_participants(grant, [self.b_viewer.id], self.b_owner)

        self.assertFalse(self._on_project(self.b_viewer))

    def test_deleting_a_chat_for_good_locks_its_shares_first(self):
        chat = Channel.objects.create(
            team=self.team_a,
            kind=ChannelKind.GM,
            title="Joint",
            is_private=True,
            is_external=True,
            owner=self.a_owner,
        )
        ChannelMember.objects.create(channel=chat, user=self.a_owner, role="owner")
        self._connect()
        grant = self._offer(object_type="channel", object_id=chat.id)
        external_grants.respond_to_grant(grant, self.b_owner, accept=True)

        with CaptureQueriesContext(connection) as queries:
            delete_group_chat(chat, mode=HARD)

        sql = [q["sql"] for q in queries.captured_queries]
        locked = next(i for i, q in enumerate(sql) if "FOR UPDATE" in q and "externalgrant" in q)
        written = next(i for i, q in enumerate(sql) if "origin_notepermissionmaster" in q)
        self.assertLess(locked, written)


class HostMemberKeptTests(Base):
    def test_raising_the_ceiling_leaves_a_later_host_team_member_alone(self):
        chat = Channel.objects.create(
            team=self.team_a,
            kind=ChannelKind.GM,
            title="Joint",
            is_private=True,
            is_external=True,
            owner=self.a_owner,
        )
        ChannelMember.objects.create(channel=chat, user=self.a_owner, role="owner")
        self._connect()
        grant = self._offer(object_type="channel", object_id=chat.id, ceiling=VIEWER)
        external_grants.respond_to_grant(grant, self.b_owner, accept=True)
        TeamMembers.objects.create(team=self.team_a, attendee=self.b_owner)
        row = ChannelMember.objects.get(channel=chat, user=self.b_owner)

        external_grants.set_role_ceiling(grant, EDITOR, self.a_owner)

        self.assertEqual(
            ChannelMember.objects.get(pk=row.pk).role,
            row.role,
        )
