"""A direct chat stays with its two people while they share a team (MIP-3736).

Here `writer` and `reader` are both on two teams, `host` (where their direct chat is started) and
`second`. Neither owns a team, so either of them can leave either one. Leaving or being removed from
a team keeps the chat for both while they still share another; once they share none, a person who is
not on the team the chat was started in loses it. Everything else the team gave ends with the team.
"""

import json
from unittest import mock

from django.contrib.auth import get_user_model
from django.test import override_settings
from django.utils import timezone

from origin.models.chat.draft_models import ChatDraft
from origin.models.chat.unified_models import (
    Channel,
    ChannelKind,
    ChannelMember,
    Flag,
    Message,
    MessageReminder,
)
from origin.models.common.inbox_models import InboxItems
from origin.models.common.team_models import TeamMaster, TeamMembers
from origin.models.note.chat_note_models import ChatNoteMaster
from origin.models.project.prj_models import ProjectMaster, ProjectMembers
from origin.search_engine.acl_dirty import SearchAclDirty
from origin.search_engine.agent.acl import chat_note_acl_user_ids
from origin.search_engine.chunkers.note_chunker import iter_chat_note_chunks
from origin.services import realtime_push
from origin.services.account_deletion import delete_account
from origin.services.message_reminders import fire as fire_reminder
from origin.services.team_membership import add_team_member, remove_team_member
from origin.services.unread_badge import unread_badge_total
from origin.tests.test_base import BaseAPITestCase
from origin.views.utils.chat_note_target import ChatNoteTargetNotFound, resolve_chat_note_target
from origin.views.utils.note_role import chat_note_reader_pairs, get_effective_role

User = get_user_model()

CHANNELS = "/api/v3/channels/"
ACTIVITIES = "/api/v3/activities/"
LEAVE_TEAM = "/api/v2/team/leave/"
REMOVE_MEMBER = "/api/v2/team/member/remove/"
NOTE_TYPE_CHAT = 3
SOCKETS = "http://sockets.internal:8889"


class _Base(BaseAPITestCase):
    def setUp(self):
        super().setUp()
        self.boss = self._person("boss")
        self.writer = self._person("writer")
        self.reader = self._person("reader")
        self.host = self._team("Host", self.writer, self.reader)
        self.second = self._team("Second", self.writer, self.reader)
        self.dm = self._start_dm(self.host, self.writer, self.reader)

    # -- fixtures ---------------------------------------------------------------------------

    def _person(self, name):
        return User.objects.create_user(
            username=name, email=f"{name}@example.com", password="pw123456"
        )

    def _team(self, name, *members):
        team = TeamMaster.objects.create(
            team_name=name, team_email=f"{name.lower()}@example.com", owner=self.boss
        )
        for person in (self.boss, *members):
            TeamMembers.objects.create(team=team, attendee=person)
        return team

    def _start_dm(self, team, sender, other, expect=201):
        self.authenticate(sender)
        res = self.client.post(
            CHANNELS,
            {"kind": ChannelKind.DM, "team_id": str(team.team_id), "other_user_id": str(other.id)},
            format="json",
        )
        self.assertEqual(res.status_code, expect, res.content[:300])
        return res.json()["channel"]["id"]

    # -- acts -------------------------------------------------------------------------------

    def _leave(self, person, team):
        self.authenticate(person)
        with self.captureOnCommitCallbacks(execute=True):
            res = self.client.post(
                LEAVE_TEAM,
                {"team_id": str(team.team_id), "attendee_id": str(person.id)},
                format="json",
            )
        self.assertEqual(res.status_code, 200, res.content[:300])

    def _remove(self, person, team):
        self.authenticate(self.boss)
        with self.captureOnCommitCallbacks(execute=True):
            res = self.client.post(
                REMOVE_MEMBER,
                {"team_id": str(team.team_id), "user_id": str(person.id)},
                format="json",
            )
        self.assertEqual(res.status_code, 200, res.content[:300])

    def _say(self, sender, channel_id, text="hello"):
        self.authenticate(sender)
        with self.captureOnCommitCallbacks(execute=True):
            res = self.client.post(
                f"{CHANNELS}{channel_id}/messages/",
                {"body": [{"type": "paragraph", "content": text}], "body_text": text},
                format="json",
            )
        self.assertEqual(res.status_code, 201, res.content[:300])
        return res.json()["id"]

    # -- what a person has ------------------------------------------------------------------

    def _has(self, person, channel_id=None):
        return ChannelMember.objects.filter(
            channel_id=channel_id or self.dm, user=person, is_deleted=False
        ).exists()

    def _listed(self, person, team):
        self.authenticate(person)
        res = self.client.get(f"{CHANNELS}ids/", {"team_id": str(team.team_id)})
        self.assertEqual(res.status_code, 200, res.content[:300])
        return {row["id"] for row in res.json()["channels"]}

    def _texts(self, person, channel_id=None):
        self.authenticate(person)
        res = self.client.get(f"{CHANNELS}{channel_id or self.dm}/messages/")
        self.assertEqual(res.status_code, 200, res.content[:300])
        return [m["bodyText"] for m in res.json()["data"]["messages"]]


class LeavingTheHostTeamTests(_Base):
    def test_leaving_keeps_the_chat_for_both_with_its_history(self):
        self._say(self.reader, self.dm, "before")

        self._leave(self.writer, self.host)

        for person in (self.writer, self.reader):
            with self.subTest(person=person.username):
                self.assertIn(self.dm, self._listed(person, self.second))
                self.assertIn("before", self._texts(person))

    def test_being_removed_keeps_it_too(self):
        self._say(self.reader, self.dm, "before")

        self._remove(self.writer, self.host)

        self.assertIn(self.dm, self._listed(self.writer, self.second))
        self.assertIn("before", self._texts(self.writer))

    def test_messages_reach_both_afterwards(self):
        self._leave(self.writer, self.host)

        self._say(self.writer, self.dm, "from the one who left")
        self._say(self.reader, self.dm, "back")

        for person in (self.writer, self.reader):
            with self.subTest(person=person.username):
                self.assertEqual(self._texts(person), ["from the one who left", "back"])
        self.assertEqual(unread_badge_total(self.writer.id, self.second.team_id), 1)

    def test_its_mention_is_in_the_feed_of_the_team_they_still_share(self):
        self._leave(self.writer, self.host)
        mention = [{"type": "mention", "props": {"userId": str(self.writer.id), "user": "writer"}}]
        self.authenticate(self.reader)
        res = self.client.post(
            f"{CHANNELS}{self.dm}/messages/",
            {"body": [{"type": "paragraph", "content": mention}], "body_text": "@writer"},
            format="json",
        )
        self.assertEqual(res.status_code, 201, res.content[:300])

        self.authenticate(self.writer)
        feed = self.client.get(ACTIVITIES, {"team_id": str(self.second.team_id)}).json()

        self.assertEqual([r["messageId"] for r in feed["activities"]], [res.json()["id"]])

    def test_a_waiting_draft_in_it_stays(self):
        ChatDraft.objects.create(
            user=self.writer,
            channel_id=self.dm,
            body=[],
            body_text="half written",
            expires_at=timezone.now() + timezone.timedelta(days=1),
        )

        self._leave(self.writer, self.host)

        self.assertTrue(ChatDraft.objects.filter(user=self.writer, channel_id=self.dm).exists())

    def test_group_and_project_chats_of_the_team_left_end(self):
        group = Channel.objects.create(team=self.host, kind=ChannelKind.GM, title="two of us")
        several = Channel.objects.create(team=self.host, kind=ChannelKind.MDM, title="")
        for channel in (group, several):
            for person in (self.writer, self.reader):
                ChannelMember.objects.create(channel=channel, user=person)
        project = ProjectMaster.objects.create(team=self.host, project_name="P", owner=self.boss)
        ProjectMembers.objects.create(team=self.host, project=project, attendee=self.writer)
        pm = Channel.objects.get(kind=ChannelKind.PM, project=project)

        self._leave(self.writer, self.host)

        for channel in (group, several, pm):
            with self.subTest(kind=ChannelKind(channel.kind).label):
                self.assertFalse(self._has(self.writer, channel.id))
        self.assertTrue(self._has(self.reader, group.id))

    def test_a_chat_with_somebody_who_is_only_on_that_team_ends(self):
        only_here = self._person("onlyhere")
        TeamMembers.objects.create(team=self.host, attendee=only_here)
        theirs = self._start_dm(self.host, self.writer, only_here)

        self._leave(self.writer, self.host)

        self.assertFalse(self._has(self.writer, theirs))
        self.assertTrue(self._has(only_here, theirs))
        self.assertTrue(self._has(self.writer))

    def test_sharing_no_live_team_it_ends_as_before(self):
        self.second.is_deleted = True
        self.second.save(update_fields=["is_deleted"])

        self._leave(self.writer, self.host)

        self.assertFalse(self._has(self.writer))
        self.assertTrue(self._has(self.reader))

    def test_owning_a_team_counts_as_being_on_it(self):
        third = TeamMaster.objects.create(
            team_name="Third", team_email="third@example.com", owner=self.writer
        )
        TeamMembers.objects.create(team=third, attendee=self.reader)
        self._leave(self.writer, self.second)

        self._leave(self.writer, self.host)

        self.assertTrue(self._has(self.writer))
        self.assertIn(self.dm, self._listed(self.writer, third))


class SharingNoTeamAnyMoreTests(_Base):
    """The writer has left the host team and keeps the chat through `second`."""

    def setUp(self):
        super().setUp()
        self._leave(self.writer, self.host)
        self.assertTrue(self._has(self.writer))

    def test_leaving_the_last_shared_team_ends_it_for_the_one_off_the_host_team(self):
        self._leave(self.writer, self.second)

        self.assertFalse(self._has(self.writer))
        self.assertTrue(self._has(self.reader))

    def test_it_ends_when_the_other_person_leaves_the_shared_team(self):
        self._leave(self.reader, self.second)

        self.assertFalse(self._has(self.writer))
        self.assertTrue(self._has(self.reader))
        self.authenticate(self.writer)
        self.assertNotEqual(self.client.get(f"{CHANNELS}{self.dm}/messages/").status_code, 200)

    def test_it_ends_when_the_other_person_is_removed_from_the_shared_team(self):
        self._remove(self.reader, self.second)

        self.assertFalse(self._has(self.writer))
        self.assertTrue(self._has(self.reader))

    def test_the_other_leaving_the_host_team_keeps_both(self):
        self._leave(self.reader, self.host)

        self.assertTrue(self._has(self.writer))
        self.assertTrue(self._has(self.reader))

    def test_both_off_the_host_team_both_lose_it_with_the_shared_team(self):
        self._leave(self.reader, self.host)

        self._leave(self.reader, self.second)

        self.assertFalse(self._has(self.writer))
        self.assertFalse(self._has(self.reader))

    def test_it_stays_while_another_team_is_still_shared(self):
        third = self._team("Third", self.writer, self.reader)

        self._leave(self.reader, self.second)

        self.assertTrue(self._has(self.writer))
        self.assertIn(self.dm, self._listed(self.writer, third))

    def test_deleting_the_other_account_ends_it(self):
        with self.captureOnCommitCallbacks(execute=True):
            delete_account(self.reader)

        self.assertFalse(self._has(self.writer))

    def test_the_draft_goes_with_it(self):
        ChatDraft.objects.create(
            user=self.writer,
            channel_id=self.dm,
            body=[],
            body_text="half written",
            expires_at=timezone.now() + timezone.timedelta(days=1),
        )

        self._leave(self.reader, self.second)

        self.assertFalse(ChatDraft.objects.filter(user=self.writer, channel_id=self.dm).exists())

    def test_the_search_acl_of_a_chat_that_ends_is_refreshed(self):
        SearchAclDirty.objects.all().delete()

        self._leave(self.reader, self.second)

        self.assertIn(
            self.dm,
            set(
                SearchAclDirty.objects.filter(scope_kind=SearchAclDirty.CHANNEL).values_list(
                    "scope_id", flat=True
                )
            ),
        )


class SomebodyWhoNeverLeftTests(_Base):
    def test_a_guest_of_the_host_team_keeps_the_chat_when_the_other_leaves(self):
        guest = self._person("guest")
        project = ProjectMaster.objects.create(team=self.host, project_name="P", owner=self.boss)
        ProjectMembers.objects.create(
            team=self.host, project=project, attendee=guest, member_role="guest"
        )
        theirs = self._start_dm(self.host, self.writer, guest)

        self._leave(self.writer, self.host)

        self.assertFalse(self._has(self.writer, theirs))
        self.assertTrue(self._has(guest, theirs))


class ChatWithYourselfTests(_Base):
    def setUp(self):
        super().setUp()
        self.own = self._start_dm(self.host, self.writer, self.writer)

    def test_it_stays_while_you_are_on_any_team(self):
        self._leave(self.writer, self.host)

        self.assertTrue(self._has(self.writer, self.own))
        self.assertIn(self.own, self._listed(self.writer, self.second))

    def test_it_ends_with_your_last_team(self):
        self._leave(self.writer, self.host)

        self._leave(self.writer, self.second)

        self.assertFalse(self._has(self.writer, self.own))


@override_settings(SOCKETS_INTERNAL_URL=SOCKETS, SOCKETS_INTERNAL_SECRET="test-only-secret")
class NoticeTests(_Base):
    """genos-sockets is told of a chat that ends, never of one that stays."""

    def setUp(self):
        super().setUp()
        patcher = mock.patch.object(realtime_push.session, "post")
        self.post = patcher.start()
        self.post.return_value = mock.Mock(status_code=200)
        self.addCleanup(patcher.stop)

    def _lost(self, person):
        """The chat ids the removal notices named for `person`, since the last call."""
        out = set()
        for call in self.post.call_args_list:
            if call.args[0] != f"{SOCKETS}/internal/membership/removed":
                continue
            payload = json.loads(call.kwargs["data"])
            if payload["userId"] == str(person.id):
                out |= {c["id"] for c in payload["channels"]}
        self.post.reset_mock()
        return out

    def test_a_kept_chat_is_not_named(self):
        for act in (self._leave, self._remove):
            with self.subTest(act=act.__name__):
                group = Channel.objects.create(team=self.host, kind=ChannelKind.GM, title="g")
                ChannelMember.objects.create(channel=group, user=self.writer)
                self.post.reset_mock()

                act(self.writer, self.host)

                lost = self._lost(self.writer)
                self.assertIn(str(group.id), lost)
                self.assertNotIn(self.dm, lost)
                add_team_member(self.host.team_id, self.writer.id)

    def test_a_chat_that_ends_later_is_named_to_the_person_who_loses_it(self):
        self._leave(self.writer, self.host)
        self.post.reset_mock()

        self._leave(self.reader, self.second)

        self.assertIn(self.dm, self._lost(self.writer))

    def test_it_is_not_named_to_the_person_who_keeps_it(self):
        self._leave(self.writer, self.host)
        self.post.reset_mock()

        self._leave(self.reader, self.second)

        self.assertNotIn(self.dm, self._lost(self.reader))

    def test_a_chat_of_another_team_that_ends_is_named_to_the_leaver(self):
        self._leave(self.writer, self.host)
        self.post.reset_mock()

        self._leave(self.writer, self.second)

        self.assertIn(self.dm, self._lost(self.writer))


class NotesOfTheTeamLeftTests(_Base):
    """The chat stays; the chat notes filed under the team that was left do not."""

    def setUp(self):
        super().setUp()
        self.host_note = self._note(self.host)
        self.second_note = self._note(self.second)

    def _note(self, team):
        return ChatNoteMaster.objects.create(
            team=team,
            owner=self.reader,
            title=f"note of {team.team_name}",
            chat_type=ChannelKind.DM,
            channel_id=self.dm,
            is_thread=False,
        )

    def _may_read(self, person, note):
        """Every way of asking who reads a chat note, which must agree."""
        answers = {
            "role": get_effective_role(person.id, NOTE_TYPE_CHAT, note.note_id) is not None,
            "batch": (str(person.id), note.note_id)
            in chat_note_reader_pairs([person.id], [note.note_id]),
            "acl set": str(person.id)
            in chat_note_acl_user_ids(
                owner_id=note.owner_id,
                chat_type_code=note.chat_type,
                channel_id=note.channel_id,
                note_id=note.note_id,
            ),
            "search chunks": any(
                str(person.id) in chunk.acl_user_ids
                for entity in iter_chat_note_chunks(note_ids=[note.note_id])
                for chunk in entity.chunks
            ),
        }
        self.assertEqual(len(set(answers.values())), 1, f"{note.title}: {answers}")
        return answers["role"]

    def test_the_one_who_left_reads_the_shared_teams_note_only(self):
        self._leave(self.writer, self.host)

        self.assertFalse(self._may_read(self.writer, self.host_note))
        self.assertTrue(self._may_read(self.writer, self.second_note))
        self.assertTrue(self._may_read(self.reader, self.host_note))

    def test_leaving_the_other_team_ends_its_notes_too(self):
        self._leave(self.writer, self.second)

        self.assertFalse(self._may_read(self.writer, self.second_note))
        self.assertTrue(self._may_read(self.writer, self.host_note))

    def test_coming_back_brings_them_back(self):
        self._leave(self.writer, self.host)

        add_team_member(self.host.team_id, self.writer.id)

        self.assertTrue(self._may_read(self.writer, self.host_note))

    def test_coming_back_refreshes_search(self):
        self._leave(self.writer, self.host)
        SearchAclDirty.objects.all().delete()

        add_team_member(self.host.team_id, self.writer.id)

        self.assertTrue(
            SearchAclDirty.objects.filter(
                scope_kind=SearchAclDirty.CHANNEL, scope_id=self.dm
            ).exists()
        )

    def test_search_is_told_to_refresh_a_chat_of_another_team_with_notes_of_this_one(self):
        SearchAclDirty.objects.all().delete()

        remove_team_member(self.second.team_id, self.writer.id)

        self.assertTrue(
            SearchAclDirty.objects.filter(
                scope_kind=SearchAclDirty.CHANNEL, scope_id=self.dm
            ).exists()
        )

    def test_no_new_note_can_be_filed_under_the_team_left(self):
        self._leave(self.writer, self.host)

        with self.assertRaises(ChatNoteTargetNotFound):
            resolve_chat_note_target(
                user_id=self.writer.id, team_id=self.host.team_id, channel_id=self.dm
            )
        target = resolve_chat_note_target(
            user_id=self.writer.id, team_id=self.second.team_id, channel_id=self.dm
        )
        self.assertEqual(str(target.channel.id), self.dm)


class ProjectSeatOnTheHostTeamTests(_Base):
    """Somebody who left and holds a project seat of the host team counts as on it, while they do."""

    def setUp(self):
        super().setUp()
        self.project = ProjectMaster.objects.create(
            team=self.host, project_name="P", owner=self.boss
        )
        self._leave(self.writer, self.host)

    def _seat(self):
        return ProjectMembers.objects.create(
            team=self.host, project=self.project, attendee=self.writer
        )

    def _end_the_seat(self):
        with self.captureOnCommitCallbacks(execute=True):
            ProjectMembers.objects.filter(project=self.project, attendee=self.writer).delete()

    def _refreshes_the_chat(self):
        return SearchAclDirty.objects.filter(
            scope_kind=SearchAclDirty.CHANNEL, scope_id=self.dm
        ).exists()

    def test_taking_and_ending_the_seat_both_refresh_search_for_the_teams_notes(self):
        ChatNoteMaster.objects.create(
            team=self.host,
            owner=self.reader,
            title="n",
            chat_type=ChannelKind.DM,
            channel_id=self.dm,
            is_thread=False,
        )
        SearchAclDirty.objects.all().delete()
        self._seat()
        self.assertTrue(self._refreshes_the_chat())

        SearchAclDirty.objects.all().delete()
        self._end_the_seat()

        self.assertTrue(self._refreshes_the_chat())

    def test_ending_the_seat_ends_a_chat_that_shares_no_team_any_more(self):
        self._seat()
        self._leave(self.writer, self.second)
        self.assertTrue(self._has(self.writer, self.dm))

        self._end_the_seat()

        self.assertFalse(self._has(self.writer, self.dm))
        self.assertTrue(self._has(self.reader, self.dm))

    def test_ending_the_seat_keeps_a_chat_that_still_shares_a_team(self):
        self._seat()

        self._end_the_seat()

        self.assertTrue(self._has(self.writer, self.dm))


class NoticesAfterLeavingTheHostTeamTests(_Base):
    """What Genos files for a person goes to a team they can open."""

    def setUp(self):
        super().setUp()
        self.message = self._say(self.reader, self.dm, "remember this")
        self._leave(self.writer, self.host)

    def test_the_badge_of_a_push_about_it_counts_a_team_they_are_on(self):
        self.assertEqual(unread_badge_total(self.writer.id, self.host.team_id), 1)
        InboxItems.objects.create(
            team=self.second,
            sender=self.boss,
            receiver=self.writer,
            item_type=1,
            item_body={},
        )

        self.assertEqual(unread_badge_total(self.writer.id, self.host.team_id), 2)

    def test_a_reminder_about_it_arrives_in_a_team_they_are_on(self):
        message = Message.objects.get(id=self.message)
        Flag.objects.create(user=self.writer, message=message)
        reminder = MessageReminder.objects.create(
            user=self.writer, message=message, remind_at=timezone.now()
        )

        with self.captureOnCommitCallbacks(execute=True):
            self.assertTrue(fire_reminder(reminder))

        self.assertEqual(InboxItems.objects.get(receiver=self.writer).team_id, self.second.team_id)


class HostTeamClosedTests(_Base):
    def test_it_goes_on_working_when_the_host_team_has_nobody_left(self):
        self._say(self.reader, self.dm, "before")
        self._leave(self.writer, self.host)
        self._leave(self.reader, self.host)
        with self.captureOnCommitCallbacks(execute=True):
            remove_team_member(self.host.team_id, self.boss.id)
        self.host.refresh_from_db()
        self.assertTrue(self.host.is_deleted)

        self._say(self.writer, self.dm, "after")

        self.assertEqual(self._texts(self.reader), ["before", "after"])
