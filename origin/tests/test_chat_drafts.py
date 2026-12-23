"""Chat drafts (MIP-3525): a message kept for one person until they send or discard it.

The person reads and discards their own from the web app. Nothing here sends one, and no route
creates one. Behind `CHAT_DRAFTS_ENABLED`; a draft lasts 7 days, one per chat and per thread,
20 per person, and is erased when its owner leaves the chat or the chat is archived.
"""

import uuid
from datetime import timedelta
from io import StringIO
from unittest import mock

from django.core.management import CommandError, call_command
from django.test import override_settings
from django.urls import reverse
from django.utils import timezone

from origin.models.chat.draft_models import ChatDraft
from origin.models.chat.unified_models import Channel, ChannelKind, ChannelMember, Message
from origin.models.common.api_key_models import ApiKey, hash_key
from origin.models.common.mcp_connection_models import McpConnection
from origin.models.common.team_models import TeamMembers
from origin.models.project.prj_models import ProjectMaster, ProjectMembers
from origin.services import chat_drafts
from origin.services.account_deletion import _delete_personal_data
from origin.services.archive import (
    archive_group_chat,
    archive_project,
    restore_group_chat,
)
from origin.services.mcp_connections import revoke_connection
from origin.services.team_membership import remove_team_member
from origin.tests.test_base import BaseAPITestCase


def _body(text="Yes, I will check it before 3 pm."):
    return [{"type": "paragraph", "content": [{"type": "text", "text": text, "styles": {}}]}]


class _Base(BaseAPITestCase):
    def setUp(self):
        super().setUp()
        self.channel = self._channel("Room", self.user, self.user2)
        self.list_url = reverse("v3_chat_drafts")

    def _channel(self, title, *members, kind=ChannelKind.GM):
        channel = Channel.objects.create(team=self.team, kind=kind, title=title, owner=members[0])
        for user in members:
            ChannelMember.objects.create(channel=channel, user=user, role="member")
        return channel

    def _message(self, channel, *, parent=None):
        seq = Message.objects.filter(channel=channel).count() + 1
        return Message.objects.create(
            channel=channel,
            sender=self.user2,
            seq=seq,
            body=_body("root"),
            body_text="root",
            is_thread_reply=parent is not None,
            thread_root=parent,
            parent=parent,
        )

    def _save(self, channel=None, user=None, *, text="hello", **kwargs):
        return chat_drafts.save_draft(
            user or self.user,
            channel or self.channel,
            body=_body(text),
            body_text=text,
            **kwargs,
        ).draft

    def _listed(self, user=None):
        self.authenticate(user or self.user)
        resp = self.client.get(self.list_url)
        self.assertEqual(resp.status_code, 200, resp.content)
        return resp.data["drafts"]

    def _delete(self, draft, user=None):
        self.authenticate(user or self.user)
        return self.client.delete(reverse("v3_chat_draft", args=[draft.id]))

    def _project_chat(self):
        project = ProjectMaster.objects.create(
            team=self.team, project_name="Apollo", owner=self.user
        )
        ProjectMembers.objects.create(project=project, attendee=self.user)
        ProjectMembers.objects.create(project=project, attendee=self.user2)
        return project, Channel.objects.get(project=project, kind=ChannelKind.PM)


class SwitchOffTests(_Base):
    def test_the_switch_is_off_by_default(self):
        from django.conf import settings

        self.assertFalse(settings.CHAT_DRAFTS_ENABLED)

    def test_both_routes_answer_404(self):
        draft = self._save()
        self.authenticate()
        self.assertEqual(self.client.get(self.list_url).status_code, 404)
        self.assertEqual(self._delete(draft).status_code, 404)
        self.assertTrue(ChatDraft.objects.filter(pk=draft.pk).exists())

    def test_runtime_config_does_not_name_the_feature(self):
        self.authenticate()
        resp = self.client.get(reverse("runtime_config"))
        self.assertNotIn("chat_drafts", resp.data)


@override_settings(CHAT_DRAFTS_ENABLED=True)
class ReadAndDiscardTests(_Base):
    def test_runtime_config_names_the_feature(self):
        self.authenticate()
        resp = self.client.get(reverse("runtime_config"))
        self.assertIs(resp.data["chat_drafts"], True)

    def test_signed_out_is_401(self):
        self.assertEqual(self.client.get(self.list_url).status_code, 401)

    def test_the_owner_reads_their_draft(self):
        draft = self._save(text="hello there", app="claude")
        (row,) = self._listed()
        self.assertEqual(str(row["id"]), str(draft.id))
        self.assertEqual(row["channel_id"], str(self.channel.id))
        self.assertIsNone(row["thread_root_id"])
        self.assertEqual(row["body"], _body("hello there"))
        self.assertEqual(row["body_text"], "hello there")
        self.assertEqual(row["app"], "claude")
        self.assertAlmostEqual(
            (draft.expires_at - draft.ts_updated_at).total_seconds(), 7 * 86400, delta=5
        )
        self.assertEqual(row["expires_at"], draft.expires_at.isoformat())

    def test_another_person_in_the_chat_sees_nothing_and_cannot_discard(self):
        draft = self._save()
        self.assertEqual(self._listed(self.user2), [])
        self.assertEqual(self._delete(draft, self.user2).status_code, 404)
        self.assertTrue(ChatDraft.objects.filter(pk=draft.pk).exists())

    def test_discard(self):
        draft = self._save()
        self.assertEqual(self._delete(draft).status_code, 204)
        self.assertFalse(ChatDraft.objects.filter(pk=draft.pk).exists())
        self.assertEqual(self._delete(draft).status_code, 404)

    def test_an_unknown_id_is_404(self):
        self.authenticate()
        resp = self.client.delete(reverse("v3_chat_draft", args=[uuid.uuid4()]))
        self.assertEqual(resp.status_code, 404)

    def test_an_api_key_cannot_read_drafts(self):
        ApiKey.objects.create(
            user=self.user, name="k", key_hash=hash_key("gnos_draft_key"), prefix="gnos_draft"
        )
        self.client.credentials(HTTP_AUTHORIZATION="Bearer gnos_draft_key")
        self.assertEqual(self.client.get(self.list_url).status_code, 401)

    def test_the_list_costs_the_same_with_one_draft_or_many(self):
        self._save()
        self.authenticate()
        self.client.get(self.list_url)
        with self.assertNumQueries(2):
            self.client.get(self.list_url)
        for n in range(5):
            self._save(self._channel(f"c{n}", self.user, self.user2))
        with self.assertNumQueries(2):
            self.client.get(self.list_url)


@override_settings(CHAT_DRAFTS_ENABLED=True)
class SaveTests(_Base):
    def test_one_per_chat_a_newer_one_replaces_it(self):
        first = chat_drafts.save_draft(self.user, self.channel, body=_body("a"), body_text="a")
        second = chat_drafts.save_draft(self.user, self.channel, body=_body("b"), body_text="b")
        self.assertFalse(first.replaced)
        self.assertTrue(second.replaced)
        (row,) = self._listed()
        self.assertEqual(row["body_text"], "b")
        # A new id: discarding the draft that was on screen does not discard the newer one.
        self.assertNotEqual(first.draft.id, second.draft.id)

    def test_a_thread_has_its_own_draft(self):
        root = self._message(self.channel)
        self._save(text="chat")
        self._save(text="thread", thread_root=root)
        self._save(text="thread again", thread_root=root)
        rows = {r["body_text"]: r["thread_root_id"] for r in self._listed()}
        self.assertEqual(rows, {"chat": None, "thread again": str(root.id)})

    def test_two_people_each_keep_their_own(self):
        self._save(text="mine")
        self._save(user=self.user2, text="theirs")
        self.assertEqual([r["body_text"] for r in self._listed()], ["mine"])
        self.assertEqual([r["body_text"] for r in self._listed(self.user2)], ["theirs"])

    def test_at_most_twenty_waiting(self):
        channels = [self._channel(f"c{n}", self.user) for n in range(20)]
        for channel in channels:
            self._save(channel)
        with self.assertRaises(chat_drafts.DraftRefused) as caught:
            self._save(self.channel)
        self.assertEqual(caught.exception.code, "too_many")
        # Replacing one of the twenty is not a twenty-first.
        self._save(channels[0], text="newer")
        self.assertEqual(ChatDraft.objects.filter(user=self.user).count(), 20)

    def test_an_expired_draft_does_not_count(self):
        channels = [self._channel(f"c{n}", self.user) for n in range(20)]
        for channel in channels:
            self._save(channel)
        ChatDraft.objects.filter(channel=channels[0]).update(expires_at=timezone.now())
        self._save(self.channel)

    def _refused(self, code, *args, **kwargs):
        with self.assertRaises(chat_drafts.DraftRefused) as caught:
            self._save(*args, **kwargs)
        self.assertEqual(caught.exception.code, code)
        self.assertFalse(ChatDraft.objects.exists())

    def test_not_a_member(self):
        self._refused("not_found", self._channel("theirs", self.user2))

    def test_a_deleted_chat(self):
        Channel.objects.filter(pk=self.channel.pk).update(is_deleted=True)
        self.channel.refresh_from_db()
        self._refused("not_found")

    def test_an_archived_chat(self):
        archive_group_chat(self.channel, actor=self.user)
        self._refused("read_only")

    def test_an_archived_project(self):
        project, channel = self._project_chat()
        archive_project(project, actor=self.user)
        channel.refresh_from_db()
        self._refused("read_only", channel)

    def test_a_reply_is_not_a_thread_root(self):
        root = self._message(self.channel)
        reply = self._message(self.channel, parent=root)
        self._refused("not_found", thread_root=reply)

    def test_a_thread_of_another_chat(self):
        other = self._channel("other", self.user)
        self._refused("not_found", thread_root=self._message(other))


@override_settings(CHAT_DRAFTS_ENABLED=True)
class ErasingTests(_Base):
    def assertErased(self, draft):
        self.assertFalse(ChatDraft.objects.filter(pk=draft.pk).exists())

    def assertKept(self, draft):
        self.assertTrue(ChatDraft.objects.filter(pk=draft.pk).exists())

    def test_an_expired_draft_is_not_served_and_the_sweep_erases_it(self):
        draft = self._save()
        other = self._save(user=self.user2)
        ChatDraft.objects.filter(pk=draft.pk).update(
            expires_at=timezone.now() - timedelta(seconds=1)
        )
        self.assertEqual(self._listed(), [])
        self.assertEqual(chat_drafts.erase_dead_drafts(), 1)
        self.assertErased(draft)
        self.assertKept(other)

    def test_leaving_the_chat_erases_the_leavers_draft_only(self):
        mine, theirs = self._save(), self._save(user=self.user2)
        self.authenticate(self.user2)
        url = reverse("v3_channel_member_detail", args=[self.channel.id, self.user2.id])
        self.assertEqual(self.client.delete(url).status_code, 204)
        self.assertErased(theirs)
        self.assertKept(mine)

    def test_leaving_a_project_erases_the_draft_of_its_chat(self):
        project, channel = self._project_chat()
        draft = self._save(channel, self.user2)
        ProjectMembers.objects.filter(project=project, attendee=self.user2).delete()
        self.assertErased(draft)

    def test_leaving_the_team_erases_the_drafts_of_its_chats(self):
        draft = self._save(user=self.user2)
        membership = TeamMembers.objects.get(team=self.team, attendee=self.user2)
        remove_team_member(self.team.team_id, membership.attendee_id)
        self.assertErased(draft)

    def test_archiving_the_chat_erases_every_draft_of_it(self):
        other_chat = self._save(self._channel("other", self.user))
        mine, theirs = self._save(), self._save(user=self.user2)
        archive_group_chat(self.channel, actor=self.user)
        self.assertErased(mine)
        self.assertErased(theirs)
        self.assertKept(other_chat)
        restore_group_chat(self.channel, actor=self.user)
        self.assertErased(mine)

    def test_archiving_a_project_erases_the_drafts_of_its_chat(self):
        project, channel = self._project_chat()
        draft, other = self._save(channel), self._save()
        archive_project(project, actor=self.user)
        self.assertErased(draft)
        self.assertKept(other)

    def test_account_deletion_erases_the_drafts(self):
        draft, other = self._save(user=self.user2), self._save()
        _delete_personal_data(self.user2)
        self.assertErased(draft)
        self.assertKept(other)

    def _connection(self):
        from oauth2_provider.models import get_application_model

        application = get_application_model().objects.create(
            name="App",
            client_type="public",
            authorization_grant_type="authorization-code",
            redirect_uris="https://app.example.com/cb",
        )
        return McpConnection.objects.create(
            user=self.user,
            application=application,
            scope="write",
            default_team=self.team,
            team_ids=[str(self.team.team_id)],
        )

    def test_disconnecting_the_app_erases_its_drafts(self):
        connection = self._connection()
        draft = self._save(mcp_connection=connection)
        other = self._save(self._channel("other", self.user))
        revoke_connection(connection)
        self.assertErased(draft)
        self.assertKept(other)

    def _key(self):
        return ApiKey.objects.create(
            user=self.user, name="k", key_hash=hash_key("gnos_k"), prefix="gnos_k"
        )

    def test_a_draft_of_an_ended_key_is_not_served_and_the_sweep_erases_it(self):
        for field, value in (("revoked_at", timezone.now()), ("expires_at", timezone.now())):
            with self.subTest(field=field):
                ApiKey.objects.all().delete()
                key = self._key()
                draft = self._save(api_key=key)
                ApiKey.objects.filter(pk=key.pk).update(**{field: value})
                self.assertEqual(self._listed(), [])
                self.assertEqual(chat_drafts.erase_dead_drafts(), 1)
                self.assertErased(draft)

    def test_a_paused_key_hides_its_draft_and_keeps_it(self):
        key = self._key()
        draft = self._save(api_key=key)
        ApiKey.objects.filter(pk=key.pk).update(suspended_at=timezone.now())
        self.assertEqual(self._listed(), [])
        self.assertEqual(chat_drafts.erase_dead_drafts(), 0)
        self.assertKept(draft)

    def test_a_membership_that_ended_without_a_hook_is_not_served_and_is_swept(self):
        project, project_channel = self._project_chat()
        in_group = self._save(user=self.user2)
        in_project = self._save(project_channel, self.user2)
        ChannelMember.objects.filter(channel=self.channel, user=self.user2).update(is_deleted=True)
        ProjectMembers.objects.filter(project=project, attendee=self.user2).update(attendee=None)
        self.assertEqual(self._listed(self.user2), [])
        self.assertEqual(chat_drafts.erase_dead_drafts(), 2)
        self.assertErased(in_group)
        self.assertErased(in_project)

    def test_a_chat_that_is_gone_or_archived_without_a_hook_is_swept(self):
        deleted = self._save()
        archived = self._save(self._channel("other", self.user))
        Channel.objects.filter(pk=deleted.channel_id).update(is_deleted=True)
        Channel.objects.filter(pk=archived.channel_id).update(archived_at=timezone.now())
        self.assertEqual(self._listed(), [])
        self.assertEqual(chat_drafts.erase_dead_drafts(), 2)

    def test_the_sweep_keeps_a_live_draft(self):
        _, project_channel = self._project_chat()
        root = self._message(self.channel)
        self._save()
        self._save(thread_root=root)
        self._save(project_channel)
        self._save(mcp_connection=self._connection(), channel=self._channel("x", self.user))
        self._save(api_key=self._key(), channel=self._channel("y", self.user))
        self.assertEqual(chat_drafts.erase_dead_drafts(), 0)
        self.assertEqual(len(self._listed()), 5)

    def test_the_reminder_tick_runs_the_sweep_with_the_switch_off(self):
        draft = self._save()
        ChatDraft.objects.update(expires_at=timezone.now())
        out = StringIO()
        with override_settings(CHAT_DRAFTS_ENABLED=False):
            call_command("message_reminder_tick", stdout=out)
        self.assertErased(draft)
        self.assertIn("chat_drafts: 1 erased", out.getvalue())

    def test_a_failing_erase_lets_the_rest_of_the_tick_run_and_marks_the_run_failed(self):
        out = StringIO()
        with mock.patch.object(chat_drafts, "erase_dead_drafts", side_effect=RuntimeError):
            with self.assertRaises(CommandError):
                call_command("message_reminder_tick", stdout=out)
        self.assertIn("trial_notice:", out.getvalue())
