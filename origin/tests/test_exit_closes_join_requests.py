"""An exit closes the person's pending requests, and open apps learn of it (MIP-3460).

Leaving a project, leaving or being removed from a group chat, a guest losing their last project,
and account deletion.
"""

from __future__ import annotations

from datetime import timedelta
from unittest import mock

from django.utils import timezone

from origin.models.chat.unified_models import Channel, ChannelKind, ChannelMember
from origin.models.common.inbox_models import InboxItems
from origin.models.common.notification_models import EmailNotificationEvent
from origin.models.common.team_models import TeamMembers
from origin.models.project.prj_models import ProjectMembers
from origin.services import account_deletion, deleted_account_leftovers, realtime_push
from origin.services.member_roles import GUEST
from origin.tests.test_deleted_account_derived_names import _CLIENT, NAME, _client
from origin.tests.test_deleted_account_derived_names import Base as DeletionBase

from .test_member_removal import Base

LEAVE_PROJECT = "/api/v2/project/leave/"


def _status(item):
    item.refresh_from_db()
    return item.request_status


class _Requests(Base):
    def setUp(self):
        super().setUp()
        self.group = self.make_group("G")
        self.other_group = self.make_group("H")

    def make_group(self, title):
        channel = Channel.objects.create(
            team=self.team, kind=ChannelKind.GM, title=title, owner=self.owner
        )
        for user in (self.owner, self.viewer):
            ChannelMember.objects.create(channel=channel, user=user, role="member")
        return channel

    def pending(self, item_type, sender=None, **optionals):
        return InboxItems.objects.create(
            team=self.team,
            sender=sender or self.viewer,
            receiver=self.owner,
            item_type=item_type,
            item_body={"title": "t", "text": "x"},
            item_optionals=optionals,
        )

    def project_request(self, project=None, **kw):
        return self.pending(2, project_id=(project or self.project).project_id, **kw)

    def group_request(self, channel=None, **kw):
        return self.pending(3, gm_id=str((channel or self.group).id), **kw)

    def leave_project(self, user, project=None):
        self.auth(user)
        return self.client.post(
            LEAVE_PROJECT,
            {
                "team_id": str(self.team.team_id),
                "project_id": (project or self.project).project_id,
                "attendee_id": str(user.id),
            },
            format="json",
        )

    def delete_from_group(self, actor, user, channel=None):
        self.auth(actor)
        return self.client.delete(
            f"/api/v3/channels/{(channel or self.group).id}/members/{user.id}/"
        )


class LeaveProjectTests(_Requests):
    def test_leaving_withdraws_the_request_for_that_project_only(self):
        here = self.project_request()
        there = self.project_request(self.other_project)
        group = self.group_request()
        with mock.patch.object(realtime_push, "push_inbox_changed") as push:
            res = self.leave_project(self.viewer)
        self.assertEqual(res.status_code, 200, res.content)
        self.assertEqual(_status(here), "rejected")
        self.assertEqual(_status(there), "pending")
        self.assertEqual(_status(group), "pending")
        push.assert_called_once_with(self.owner.id, self.team.team_id)

    def test_a_leave_that_removes_nothing_withdraws_nothing(self):
        ProjectMembers.objects.filter(project=self.project, attendee=self.viewer).delete()
        asked = self.project_request()
        self.assertEqual(self.leave_project(self.viewer).status_code, 404)
        self.assertEqual(_status(asked), "pending")


class GroupRemovalTests(_Requests):
    def test_leaving_a_group_withdraws_the_request_for_that_group_only(self):
        here = self.group_request()
        there = self.group_request(self.other_group)
        project = self.project_request()
        self.assertEqual(self.delete_from_group(self.viewer, self.viewer).status_code, 204)
        self.assertEqual(_status(here), "rejected")
        self.assertEqual(_status(there), "pending")
        self.assertEqual(_status(project), "pending")

    def test_being_removed_from_a_group_withdraws_it_too(self):
        here = self.pending(3, gm_id=str(self.group.id).upper())
        self.assertEqual(self.delete_from_group(self.owner, self.viewer).status_code, 204)
        self.assertEqual(_status(here), "rejected")

    def test_somebody_already_gone_keeps_their_new_request(self):
        ChannelMember.objects.filter(channel=self.group, user=self.viewer).update(is_deleted=True)
        asked = self.group_request()
        self.assertEqual(self.delete_from_group(self.owner, self.viewer).status_code, 204)
        self.assertEqual(_status(asked), "pending")

    def test_a_refused_removal_withdraws_nothing(self):
        ChannelMember.objects.create(channel=self.group, user=self.editor, role="member")
        asked = self.group_request()
        self.assertEqual(self.delete_from_group(self.editor, self.viewer).status_code, 403)
        self.assertEqual(_status(asked), "pending")


class SharedChatRemovalTests(_Requests):
    """Another team's manager takes one of their own people out of a shared chat: the grant
    decides, so it is stubbed here."""

    def setUp(self):
        super().setUp()
        Channel.objects.filter(pk=self.group.pk).update(is_external=True)
        ChannelMember.objects.create(channel=self.group, user=self.editor, role="member")

    def remove(self, removed):
        views = "origin.views.chat.channel_views"
        with mock.patch(f"{views}.grant_admitting", return_value=object()):
            with mock.patch(f"{views}.remove_external_participants", return_value=removed):
                return self.delete_from_group(self.editor, self.viewer)

    def test_the_request_for_the_chat_is_withdrawn(self):
        asked = self.group_request()
        self.assertEqual(self.remove([str(self.viewer.id)]).status_code, 204)
        self.assertEqual(_status(asked), "rejected")

    def test_it_stays_when_the_grant_removes_nobody(self):
        asked = self.group_request()
        self.assertEqual(self.remove([]).status_code, 204)
        self.assertEqual(_status(asked), "pending")


class GuestLastProjectTests(_Requests):
    def setUp(self):
        super().setUp()
        TeamMembers.objects.filter(team=self.team, attendee=self.viewer).delete()
        ProjectMembers.objects.filter(attendee=self.viewer).update(member_role=GUEST)

    def only_in_one_project(self):
        ProjectMembers.objects.filter(project=self.other_project, attendee=self.viewer).delete()

    def requests(self):
        return self.project_request(), self.group_request()

    def test_removed_from_the_only_project_every_request_is_withdrawn(self):
        self.only_in_one_project()
        rows = self.requests()
        self.auth(self.owner)
        self.assertEqual(self.remove_project(self.viewer).status_code, 200)
        self.assertEqual([_status(r) for r in rows], ["rejected", "rejected"])

    def test_leaving_the_only_project_does_the_same(self):
        self.only_in_one_project()
        rows = self.requests()
        self.assertEqual(self.leave_project(self.viewer).status_code, 200)
        self.assertEqual([_status(r) for r in rows], ["rejected", "rejected"])

    def test_with_another_project_left_the_other_requests_stay(self):
        project, group = self.requests()
        self.auth(self.owner)
        self.assertEqual(self.remove_project(self.viewer).status_code, 200)
        self.assertEqual(_status(project), "rejected")
        self.assertEqual(_status(group), "pending")


class DeletedAccountRequestTests(DeletionBase):
    def setUp(self):
        super().setUp()
        self.old = timezone.now() - timedelta(days=3)

    def pending(self):
        item = InboxItems.objects.create(
            team=self.team,
            sender=self.doomed,
            receiver=self.mate,
            item_type=2,
            item_body={"title": f"{NAME} wants to join", "text": NAME},
            item_optionals={"project_id": 1, "note": NAME},
        )
        InboxItems.objects.filter(pk=item.pk).update(ts_updated_at=self.old)
        return item

    def assert_blank(self, item):
        item.refresh_from_db()
        self.assertTrue(item.is_deleted)
        self.assertIsNone(item.sender_id)
        self.assertIsNone(item.item_body)
        self.assertIsNone(item.item_optionals)
        self.assertNotEqual(item.request_status, "pending")

    def test_the_open_app_is_told_and_the_delta_sync_says_the_card_is_gone(self):
        item = self.pending()
        self.client.force_authenticate(self.mate)
        params = {"team_id": str(self.team.team_id), "since": self.old.isoformat()}
        with mock.patch(_CLIENT, return_value=_client()):
            with mock.patch.object(realtime_push, "push_inbox_changed") as push:
                account_deletion.delete_account(self.doomed)
        push.assert_any_call(self.mate.id, self.team.team_id)
        self.assert_blank(item)
        res = self.client.get("/api/v2/inbox/", params)
        self.assertEqual(res.status_code, 200, res.content)
        [entry] = [e for e in res.json()["data"]["items"] if e["itemId"] == item.item_id]
        self.assertTrue(entry["isDeleted"])
        self.assertNotIn(NAME, str(entry))
        full = self.client.get("/api/v2/inbox/", {"team_id": str(self.team.team_id)}).json()
        self.assertNotIn(item.item_id, [e["itemId"] for e in full["data"]["items"]])

    def test_the_email_row_about_the_request_loses_the_name(self):
        item = self.pending()
        mail = EmailNotificationEvent.objects.create(
            user=self.mate,
            category="inbox",
            title=f"{NAME} wants to join",
            body=NAME,
            actor_name=NAME,
            inbox_item=item,
        )
        with mock.patch(_CLIENT, return_value=_client()):
            account_deletion.delete_account(self.doomed)
        mail.refresh_from_db()
        self.assertNotIn(NAME, mail.title + mail.body + mail.actor_name)

    def test_requests_close_before_the_memberships_end(self):
        item = self.pending()
        seen = []

        def record(*args, **kwargs):
            seen.append(
                (
                    _status(item),
                    TeamMembers.objects.filter(attendee=self.doomed, is_deleted=False).exists(),
                )
            )

        with mock.patch(_CLIENT, return_value=_client()):
            with mock.patch.object(account_deletion, "_cut_off_open_sockets", side_effect=record):
                account_deletion.delete_account(self.doomed)
        self.assertEqual(seen, [("rejected", True)])

    def test_the_prune_leaves_the_same_blank_row(self):
        item = self.pending()
        type(self.doomed).objects.filter(pk=self.doomed.pk).update(is_deleted=True)
        with mock.patch(_CLIENT, return_value=_client(buckets=[NAME])):
            with mock.patch.object(realtime_push, "push_inbox_changed") as push:
                result = deleted_account_leftovers.prune(apply=True)
                again = deleted_account_leftovers.prune(apply=False)
        self.assertEqual(result.by_table["inbox_requests_sent"], 1)
        self.assertNotIn("inbox_requests_sent", again.by_table)
        push.assert_any_call(self.mate.id, self.team.team_id)
        self.assert_blank(item)

    def test_the_prune_tells_the_receivers_also_when_a_later_step_fails(self):
        InboxItems.objects.create(
            team=self.team,
            sender=self.doomed,
            receiver=self.mate,
            item_type=9,
            item_body={"title": f"Reminder about {NAME}'s message", "text": "preview"},
            item_optionals={"sender_name": NAME},
        )
        type(self.doomed).objects.filter(pk=self.doomed.pk).update(is_deleted=True)
        with mock.patch(_CLIENT, return_value=_client(buckets=[NAME])):
            with mock.patch.object(realtime_push, "push_inbox_changed") as push:
                with mock.patch.object(
                    deleted_account_leftovers,
                    "_scrub_outbox",
                    side_effect=[0, RuntimeError("late")],
                ):
                    with self.assertRaises(RuntimeError):
                        deleted_account_leftovers.prune(apply=True)
        push.assert_called_once_with(self.mate.id, self.team.team_id)
