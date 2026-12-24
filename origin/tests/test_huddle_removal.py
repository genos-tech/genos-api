"""Losing access ends the call for that person, on every path that takes it away (MIP-3531).

genos-sockets is not configured in these tests, as everywhere in the suite, so each of them also
shows that the call ends without it. LiveKit is a pretend one (`huddle_support`): `self.asked` is what
Genos told it to do.
"""

from __future__ import annotations

import ast
from datetime import timedelta
from pathlib import Path
from unittest import mock

import requests
from django.core.management import call_command
from django.db import transaction
from django.test import SimpleTestCase, override_settings
from django.utils import timezone

from origin.models.chat.huddle_models import Huddle, HuddleParticipant
from origin.models.chat.unified_models import Channel, ChannelKind, ChannelMember
from origin.models.common.app_session_models import AppSession
from origin.models.common.team_models import TeamMaster, TeamMembers
from origin.models.common.user_models import CustomUser
from origin.models.project.prj_models import ProjectMaster, ProjectMembers
from origin.services import app_sessions, huddles, livekit, realtime_push
from origin.services.account_deletion import delete_account
from origin.services.archive import archive_group_chat, archive_project
from origin.services.channel_delete import HARD, SOFT, delete_group_chat
from origin.services.credential_revocation import end_all_credentials
from origin.services.external_grants import (
    add_external_participants,
    remove_external_participants,
    revoke_grant,
    set_role_ceiling,
)
from origin.services.group_links_places import ChannelPlace, ProjectPlace
from origin.services.member_roles import EDITOR, VIEWER
from origin.services.project_delete import delete_project
from origin.services.session_tokens import end_other_sessions
from origin.services.team_connection import get_connection, revoke_connection
from origin.services.team_membership import remove_team_member
from origin.services.team_purge import purge_team
from origin.tests.cross_team_fixtures import CrossTeamTestCase
from origin.tests.huddle_support import NOW, HuddleMixin, webhook
from origin.tests.test_base import BaseAPITestCase


class RemovalBase(HuddleMixin, CrossTeamTestCase):
    """`self.user` owns the team, the chats and the project; `self.user2` loses access."""

    def setUp(self):
        super().setUp()
        for person in (self.user, self.user2):
            ProjectMembers.objects.get_or_create(
                team=self.team, project=self.project, attendee=person
            )
        self.project_chat = Channel.objects.get(kind=ChannelKind.PM, project=self.project)

    def call_in(self, chat, *people):
        rows = [self.enter(person, chat) for person in people]
        self.push.reset_mock()
        self.asked.clear()
        return rows

    def doing(self):
        return self.captureOnCommitCallbacks(execute=True)

    def api(self, person, method, url, body=None):
        with self.doing():
            answer = getattr(self.as_user(person), method)(url, body, format="json")
        self.assertLess(answer.status_code, 300, answer.content)

    def assert_out(self, gone, stays):
        """`gone` is out of the call in LiveKit and here; `stays` was not touched."""
        self.assertEqual(self.asked, [("remove", gone.huddle.room_name, str(gone.pk))])
        self.assertFalse(HuddleParticipant.objects.filter(pk=gone.pk).exists())
        now = HuddleParticipant.objects.filter(huddle=gone.huddle, user=gone.user_id).first()
        if now is not None:
            self.assertFalse(now.present)
            self.assertIsNotNone(now.left_at)
            self.assertEqual(now.joined_at, gone.joined_at)
        stays.refresh_from_db()
        self.assertTrue(stays.present)
        event, _huddle, people = self.push.call_args.args
        self.assertEqual((event, [p["id"] for p in people]), ("huddle.updated", [str(stays.pk)]))

    def assert_ended(self, huddle):
        self.assertEqual(self.asked, [("delete", huddle.room_name)])
        huddle.refresh_from_db()
        self.assertIsNotNone(huddle.ended_at)
        self.assertFalse(huddle.participants.filter(present=True).exists())
        self.assertEqual(self.push.call_args.args[0], "huddle.ended")


class LosingAChatTests(RemovalBase):
    def member_url(self, person):
        return f"/api/v3/channels/{self.chat.id}/members/{person.id}/"

    def test_removed_from_a_chat(self):
        stays, gone = self.call_in(self.chat, self.user, self.user2)
        self.api(self.user, "delete", self.member_url(self.user2))
        self.assert_out(gone, stays)

    def test_leaving_a_chat(self):
        stays, gone = self.call_in(self.chat, self.user, self.user2)
        self.api(self.user2, "delete", self.member_url(self.user2))
        self.assert_out(gone, stays)

    def test_leaving_a_multi_person_direct_message(self):
        chat = self.make_chat(self.user, self.user2, self.a_editor, kind=ChannelKind.MDM)
        stays, gone = self.call_in(chat, self.user, self.user2)
        self.api(self.user2, "delete", f"/api/v3/channels/{chat.id}/members/{self.user2.id}/")
        self.assert_out(gone, stays)

    def test_another_chat_of_the_same_person_goes_on(self):
        self.call_in(self.chat, self.user2)
        other = self.make_chat(self.user, self.user2)
        [elsewhere] = self.call_in(other, self.user2)
        self.api(self.user, "delete", self.member_url(self.user2))
        elsewhere.refresh_from_db()
        self.assertTrue(elsewhere.present)
        self.assertEqual(len(self.asked), 1)

    def test_taken_out_by_a_mention_group_link(self):
        stays, gone = self.call_in(self.chat, self.user, self.user2)
        with self.doing():
            ChannelPlace(self.chat.id, self.team.team_id).remove(self.chat, [self.user2.id])
        self.assert_out(gone, stays)

    def test_a_group_taken_out_together_waits_for_livekit_once(self):
        people = [self.user2, self.a_editor]
        ChannelMember.objects.create(channel=self.chat, user=self.a_editor, role="member")
        self.call_in(self.chat, self.user, *people)
        self.remove_participant.side_effect = livekit.LiveKitUnavailable
        with self.assertLogs("origin.services.huddles", level="WARNING"), self.doing():
            ChannelPlace(self.chat.id, self.team.team_id).remove(self.chat, [p.id for p in people])
        self.assertEqual(self.remove_participant.call_count, 1)
        self.assertEqual(HuddleParticipant.objects.filter(present=True).count(), 1)

    def test_a_person_with_a_token_who_is_not_in_yet_is_shut_out_too(self):
        [stays] = self.call_in(self.chat, self.user)
        self.join(self.user2)
        waiting = HuddleParticipant.objects.get(user=self.user2)
        self.api(self.user, "delete", self.member_url(self.user2))
        self.assertEqual(self.asked, [("remove", waiting.huddle.room_name, str(waiting.pk))])
        self.push.assert_not_called()  # who is in did not change

    def test_the_time_they_spent_still_counts_for_the_team(self):
        _stays, gone = self.call_in(self.chat, self.user, self.user2)
        self.api(self.user, "delete", self.member_url(self.user2))
        self.assertGreaterEqual(Huddle.objects.get(pk=gone.huddle_id).participant_seconds, 590)

    def test_archived_soft_deleted_and_deleted_for_good(self):
        for name, end in (
            ("archived", archive_group_chat),
            ("deleted", lambda chat: delete_group_chat(chat, mode=SOFT)),
        ):
            with self.subTest(name):
                chat = self.make_chat(self.user, self.user2)
                row, _ = self.call_in(chat, self.user, self.user2)
                with self.doing():
                    end(chat)
                self.assert_ended(row.huddle)
        row, _ = self.call_in(self.chat, self.user, self.user2)
        with self.doing():
            delete_group_chat(self.chat, mode=HARD)
        self.assertEqual(self.asked, [("delete", f"huddle-{row.huddle_id}")])
        self.assertFalse(Huddle.objects.filter(pk=row.huddle_id).exists())


class LosingAProjectTests(RemovalBase):
    def test_removed_from_a_project(self):
        stays, gone = self.call_in(self.project_chat, self.user, self.user2)
        self.api(
            self.user,
            "post",
            "/api/v2/project/member/remove/",
            {"project_id": self.project.project_id, "user_id": str(self.user2.id)},
        )
        self.assert_out(gone, stays)

    def test_leaving_a_project(self):
        stays, gone = self.call_in(self.project_chat, self.user, self.user2)
        self.api(
            self.user2,
            "post",
            "/api/v2/project/leave/",
            {
                "team_id": str(self.team.team_id),
                "project_id": self.project.project_id,
                "attendee_id": str(self.user2.id),
            },
        )
        self.assert_out(gone, stays)

    def test_taken_out_by_a_mention_group_link(self):
        stays, gone = self.call_in(self.project_chat, self.user, self.user2)
        with self.doing():
            ProjectPlace(self.project.project_id, self.team.team_id).remove(
                self.project, [self.user2.id]
            )
        self.assert_out(gone, stays)

    def test_archived(self):
        row, _ = self.call_in(self.project_chat, self.user, self.user2)
        with self.doing():
            archive_project(self.project)
        self.assert_ended(row.huddle)

    def test_deleted(self):
        row, _ = self.call_in(self.project_chat, self.user, self.user2)
        with self.doing():
            delete_project(self.project)
        self.assert_ended(row.huddle)


class LosingATeamTests(RemovalBase):
    def test_removed_from_a_team(self):
        in_group = self.call_in(self.chat, self.user, self.user2)[1]
        in_project = self.call_in(self.project_chat, self.user, self.user2)[1]
        self.api(
            self.user,
            "post",
            "/api/v2/team/member/remove/",
            {"team_id": str(self.team.team_id), "user_id": str(self.user2.id)},
        )
        self.assertCountEqual(
            self.asked,
            [("remove", r.huddle.room_name, str(r.pk)) for r in (in_group, in_project)],
        )
        self.assertFalse(HuddleParticipant.objects.filter(user=self.user2, present=True).exists())

    def test_leaving_a_team(self):
        stays, gone = self.call_in(self.chat, self.user, self.user2)
        self.api(
            self.user2,
            "post",
            "/api/v2/team/leave/",
            {"team_id": str(self.team.team_id), "attendee_id": str(self.user2.id)},
        )
        self.assert_out(gone, stays)

    def test_a_team_that_closes_ends_its_huddles_and_the_purge_finds_none(self):
        chat, grant = self.shared_chat()
        add_external_participants(grant, [self.b_editor.id], self.b_owner)
        [guest] = self.call_in(chat, self.b_editor)
        with self.doing():
            for member in TeamMembers.objects.filter(team=self.team, is_deleted=False):
                remove_team_member(self.team.team_id, member.attendee_id)
        self.assertTrue(TeamMaster.objects.get(pk=self.team.pk).is_deleted)
        self.assertIn(("delete", guest.huddle.room_name), self.asked)
        guest.huddle.refresh_from_db()
        self.assertIsNotNone(guest.huddle.ended_at)

    def test_a_purge_closes_a_room_that_still_runs(self):
        [row] = self.call_in(self.chat, self.user)
        TeamMembers.objects.filter(team=self.team).update(is_deleted=True)
        TeamMaster.objects.filter(pk=self.team.pk).update(is_deleted=True)
        with (
            mock.patch("origin.services.demo_seeder._delete_demo_team_search_chunks"),
            self.doing(),
        ):
            self.assertTrue(purge_team(self.team.team_id).purged)
        self.assertEqual(self.asked, [("delete", f"huddle-{row.huddle_id}")])

    def test_huddles_that_ended_long_ago_are_deleted_without_a_word_to_livekit(self):
        row = self.enter(self.user)
        self.finish(row.huddle)
        with self.doing():
            Huddle.objects.all().delete()
        self.assertEqual(self.asked, [])


class LosingAShareTests(RemovalBase):
    def setUp(self):
        super().setUp()
        self.shared, self.grant = self.shared_chat()
        add_external_participants(self.grant, [self.b_editor.id], self.b_owner)

    def test_the_share_of_a_chat_is_revoked(self):
        stays, gone = self.call_in(self.shared, self.user, self.b_editor)
        with self.doing():
            revoke_grant(self.grant, self.user)
        self.assert_out(gone, stays)

    def test_one_person_is_taken_out_of_the_share(self):
        stays, gone = self.call_in(self.shared, self.user, self.b_editor)
        with self.doing():
            remove_external_participants(self.grant, [self.b_editor.id], self.b_owner)
        self.assert_out(gone, stays)

    def test_the_guest_leaves_their_own_team(self):
        stays, gone = self.call_in(self.shared, self.user, self.b_editor)
        with self.doing():
            remove_team_member(self.team_b.team_id, self.b_editor.id)
        self.assert_out(gone, stays)

    def test_the_teams_disconnect(self):
        stays, gone = self.call_in(self.shared, self.user, self.b_editor)
        with self.doing():
            revoke_connection(get_connection(self.team_a.team_id, self.team_b.team_id), self.user)
        self.assert_out(gone, stays)

    def test_the_share_of_a_project_is_revoked(self):
        grant = self.active_project_grant(EDITOR)
        add_external_participants(grant, [self.b_editor.id], self.b_owner)
        stays, gone = self.call_in(self.project_chat, self.user, self.b_editor)
        with self.doing():
            revoke_grant(grant, self.user)
        self.assert_out(gone, stays)

    def test_view_only_is_not_a_loss_of_access(self):
        rows = self.call_in(self.shared, self.user, self.b_editor)
        with self.doing():
            set_role_ceiling(self.grant, VIEWER, self.user)
        self.assertEqual(self.asked, [])
        for row in rows:
            row.refresh_from_db()
            self.assertTrue(row.present)


class LosingTheAccountTests(RemovalBase):
    def test_a_deleted_account(self):
        stays, gone = self.call_in(self.chat, self.user, self.user2)
        with self.doing():
            delete_account(self.user2)
        self.assert_out(gone, stays)
        self.assertFalse(HuddleParticipant.objects.filter(user=self.user2).exists())
        self.assertGreaterEqual(Huddle.objects.get().participant_seconds, 590)

    def test_a_deletion_that_fails_removes_nobody(self):
        self.call_in(self.chat, self.user, self.user2)
        with (
            mock.patch("origin.services.account_deletion._purge_search_engine_rows") as purge,
            self.doing(),
            self.assertRaises(RuntimeError),
        ):
            purge.side_effect = RuntimeError("boom")
            delete_account(self.user2)
        self.assertEqual(self.asked, [])
        self.assertEqual(HuddleParticipant.objects.filter(present=True).count(), 2)

    def test_a_deleted_account_that_was_the_last_of_its_team(self):
        team = self.make_team(self.c_owner, "Solo")
        chat = self.make_chat(self.c_owner, self.user, team=team)
        self.call_in(chat, self.c_owner, self.user)
        huddle = Huddle.objects.get(channel=chat)
        with self.doing():
            delete_account(self.c_owner)
        self.assertIn(("delete", huddle.room_name), self.asked)
        huddle.refresh_from_db()
        self.assertIsNotNone(huddle.ended_at)

    def test_cut_off_by_an_operator(self):
        stays, gone = self.call_in(self.chat, self.user, self.user2)
        with self.doing():
            call_command(
                "operator_cutoff",
                "user",
                str(self.user2.id),
                "--reason",
                "test",
                stdout=mock.MagicMock(),
            )
        self.assertFalse(CustomUser.objects.get(pk=self.user2.pk).is_active)
        self.assert_out(gone, stays)

    def test_a_phone_signed_out_in_settings(self):
        stays, gone = self.call_in(self.chat, self.user, self.user2)
        now = timezone.now()
        AppSession.objects.create(
            user=self.user2,
            client_id="genos-mobile",
            token_version=self.user2.token_version,
            password_stamp="x",
            held_hash="x",
            ts_created_at=now,
            ts_renewed_at=now,
            expires_at=now + timedelta(days=30),
        )
        with self.doing():
            app_sessions.sign_out(self.user2)
        self.assert_out(gone, stays)

    def test_sessions_that_are_ended(self):
        for name, end in (
            ("others", lambda: end_other_sessions(self.user2, keep_family="this-one")),
            ("reset", lambda: end_all_credentials(self.user2, by="password_reset")),
        ):
            with self.subTest(name):
                chat = self.make_chat(self.user, self.user2)
                stays, gone = self.call_in(chat, self.user, self.user2)
                with self.doing():
                    end()
                self.assert_out(gone, stays)
                self.finish(gone.huddle)

    def test_after_their_sessions_ended_the_old_token_opens_nothing_and_a_new_one_does(self):
        _stays, gone = self.call_in(self.chat, self.user, self.user2)
        with self.doing():
            end_other_sessions(self.user2)
        self.asked.clear()

        with self.doing():
            self.post_hook(webhook("participant_joined", gone.huddle, gone, sid="PA_old"))
        self.assertEqual(self.asked, [("remove", gone.huddle.room_name, str(gone.pk))])
        self.assertFalse(HuddleParticipant.objects.filter(user=self.user2, present=True).exists())

        self.asked.clear()
        with self.doing():
            again = self.enter(self.user2, sid="PA_new")
        self.assertTrue(again.present)
        self.assertNotEqual(again.pk, gone.pk)
        self.assertEqual(self.asked, [])


class JoinedWithoutAccessTests(RemovalBase):
    """LiveKit reports that someone came in: Genos looks again whether they may be there."""

    def come_in(self, row, **event):
        self.asked.clear()
        self.push.reset_mock()
        with self.doing():
            answer = self.post_hook(webhook("participant_joined", row.huddle, row, **event))
        self.assertEqual(answer.status_code, 200)

    def test_not_a_member_any_more(self):
        self.join(self.user2)
        row = HuddleParticipant.objects.get()
        ChannelMember.objects.filter(channel=self.chat, user=self.user2).update(is_deleted=True)
        self.come_in(row)
        self.assertEqual(self.asked, [("remove", row.huddle.room_name, str(row.pk))])
        self.assertFalse(HuddleParticipant.objects.filter(present=True).exists())
        self.assertIsNone(Huddle.objects.get().started_at)
        self.push.assert_not_called()

    def test_the_same_connection_told_again_is_looked_at_again(self):
        _stays, row = self.call_in(self.chat, self.user, self.user2)
        CustomUser.objects.filter(pk=self.user2.pk).update(is_active=False)
        self.come_in(row, sid=f"PA_{row.pk}")
        self.assertEqual(self.asked, [("remove", row.huddle.room_name, str(row.pk))])

    def test_a_person_without_a_row(self):
        row = self.enter(self.user)
        for identity in (str(HuddleParticipant().pk), "Alice"):
            body = webhook("participant_joined", row.huddle, row, sid="PA_9")
            body["participant"]["identity"] = identity
            self.asked.clear()
            with self.doing():
                self.post_hook(body)
            self.assertEqual(self.asked, [("remove", row.huddle.room_name, identity)])

    def test_a_huddle_that_ended_or_is_gone_is_closed_again(self):
        row = self.enter(self.user)
        huddle = row.huddle
        self.finish(huddle)
        self.come_in(row, sid="PA_2", joined=NOW + 200)
        room, token_ended = huddle.room_name, ("remove", huddle.room_name, str(row.pk))
        self.assertEqual(self.asked, [("delete", room), token_ended])
        row.refresh_from_db()
        self.assertFalse(row.present)
        Huddle.objects.all().delete()
        row.huddle = huddle
        self.come_in(row, sid="PA_3", joined=NOW + 300)
        self.assertEqual(self.asked, [("delete", room), token_ended])

    def test_leaving_an_ended_huddle_asks_nothing_of_livekit(self):
        row = self.enter(self.user)
        self.finish(row.huddle)
        self.asked.clear()
        with self.doing():
            self.leave(row)
        self.assertEqual(self.asked, [])

    def test_a_chat_that_is_gone_ends_the_huddle(self):
        now = timezone.now()
        for name, change in (
            ("archived", lambda c: Channel.objects.filter(pk=c.pk).update(archived_at=now)),
            ("deleted", lambda c: Channel.objects.filter(pk=c.pk).update(is_deleted=True)),
        ):
            with self.subTest(name):
                chat = self.make_chat(self.user, self.user2)
                [row] = self.call_in(chat, self.user)
                change(chat)
                self.come_in(row, sid="PA_2", joined=NOW + 1)
                self.assert_ended(row.huddle)
        [row] = self.call_in(self.project_chat, self.user)
        ProjectMaster.objects.filter(pk=self.project.pk).update(archived_at=now)
        self.come_in(row, sid="PA_2", joined=NOW + 1)
        self.assert_ended(row.huddle)

    def test_other_peoples_rooms_are_left_alone(self):
        row = self.enter(self.user)
        body = webhook("participant_joined", row.huddle, row)
        for name in ("someone-elses-room", "huddle-", "huddle-1"):
            body["room"]["name"] = name
            with self.doing():
                self.post_hook(body)
        self.assertEqual(self.asked, [])


class LiveKitTroubleTests(RemovalBase):
    def test_livekit_is_only_called_after_the_commit(self):
        self.call_in(self.chat, self.user, self.user2)
        depth = []
        self.remove_participant.side_effect = lambda *_: depth.append(
            len(transaction.get_connection().savepoint_ids)
        )
        before = len(transaction.get_connection().savepoint_ids)
        with self.captureOnCommitCallbacks() as callbacks:
            end_other_sessions(self.user2)
        self.remove_participant.assert_not_called()
        for callback in callbacks:
            with self.doing():
                callback()
        self.assertEqual(depth, [before])

    def test_livekit_being_down_does_not_fail_the_removal(self):
        _stays, gone = self.call_in(self.chat, self.user, self.user2)
        self.remove_participant.side_effect = livekit.LiveKitUnavailable
        with self.assertLogs("origin.services.huddles", level="WARNING") as logs:
            self.api(
                self.user, "delete", f"/api/v3/channels/{self.chat.id}/members/{self.user2.id}/"
            )
        self.assertFalse(
            ChannelMember.objects.get(channel=self.chat, user=self.user2).is_deleted is False
        )
        self.assertFalse(HuddleParticipant.objects.filter(user=self.user2, present=True).exists())
        self.assertNotIn(str(gone.pk), "\n".join(logs.output))

    def test_it_stops_asking_after_the_first_failure(self):
        for _ in range(3):
            chat = self.make_chat(self.user, self.user2)
            self.enter(self.user2, chat)
        self.remove_participant.side_effect = livekit.LiveKitUnavailable
        with self.assertLogs("origin.services.huddles", level="WARNING"), self.doing():
            end_other_sessions(self.user2)
        self.assertEqual(self.remove_participant.call_count, 1)

    @override_settings(SOCKETS_INTERNAL_URL="http://sockets.test", SOCKETS_INTERNAL_SECRET="s" * 40)
    def test_genos_sockets_being_down_does_not_keep_anyone_in(self):
        _stays, gone = self.call_in(self.chat, self.user, self.user2)
        with mock.patch.object(
            realtime_push.session, "post", side_effect=requests.ConnectionError
        ) as post:
            self.api(
                self.user, "delete", f"/api/v3/channels/{self.chat.id}/members/{self.user2.id}/"
            )
        post.assert_called()
        self.assertEqual(self.asked, [("remove", gone.huddle.room_name, str(gone.pk))])


class SwitchedOffRemovalTests(RemovalBase):
    def test_nothing_asks_livekit_and_nothing_is_read(self):
        self.call_in(self.chat, self.user, self.user2)
        self.call_in(self.project_chat, self.user, self.user2)
        with override_settings(HUDDLES_ENABLED=False):
            with self.assertNumQueries(0), self.doing():
                huddles.after_access_lost([self.user2.id])
                huddles.after_sessions_ended(self.user2.id)
                huddles.end_after_commit(channel_id__in=[self.chat.id])
                huddles.put_out_everywhere(self.user2.id)
            with self.doing():
                archive_project(self.project)
                end_all_credentials(self.user2, by="password_reset")
                remove_team_member(self.team.team_id, self.user2.id)
                delete_account(self.user2)
                delete_group_chat(self.chat, mode=HARD)
        self.assertEqual(self.asked, [])


class CostTests(HuddleMixin, BaseAPITestCase):
    def test_a_person_in_no_huddle_costs_one_query(self):
        for name in ("a", "b", "c"):
            self.enter(self.user, self.make_chat(self.user, self.make_user(name)))
        with self.assertNumQueries(1), self.captureOnCommitCallbacks(execute=True):
            huddles.after_access_lost([self.user2.id])

    def test_a_person_who_still_has_access_costs_one_query(self):
        self.enter(self.user2)
        with self.assertNumQueries(1), self.captureOnCommitCallbacks(execute=True):
            huddles.after_access_lost([self.user2.id])
        self.assertEqual(self.asked, [])


ORIGIN = Path(__file__).resolve().parents[1]
CUTS_OFF_SOCKETS = {
    "push_membership_removed",
    "push_memberships_removed",
    "push_channel_deleted",
    "push_user_disconnect",
}


class EveryCutOffReachesHuddlesTests(SimpleTestCase):
    def test_a_function_that_cuts_off_sockets_also_ends_the_call(self):
        """A new path that takes access away must do both: the two do not call each other, because
        the sockets one does nothing when genos-sockets is not configured."""
        found, missing = 0, []
        for path in sorted(ORIGIN.rglob("*.py")):
            if "tests" in path.parts or path.name == "realtime_push.py":
                continue
            source = path.read_text()
            if not any(name in source for name in CUTS_OFF_SOCKETS):
                continue
            for function in ast.walk(ast.parse(source)):
                if not isinstance(function, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    continue
                calls = [n.func for n in ast.walk(function) if isinstance(n, ast.Call)]
                if not {getattr(f, "id", "") for f in calls} & CUTS_OFF_SOCKETS:
                    continue
                found += 1
                if function.name == "_cut_off_open_sockets":
                    continue  # of a deleted account: `_disconnect_open_sockets`, next to it, does
                if not any(
                    getattr(getattr(f, "value", None), "id", "") == "huddles" for f in calls
                ):
                    missing.append(f"{path.relative_to(ORIGIN)}:{function.name}")
        self.assertGreater(found, 10)
        self.assertEqual(missing, [], "call origin.services.huddles there too")
