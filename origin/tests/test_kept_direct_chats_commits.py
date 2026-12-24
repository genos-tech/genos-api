"""A kept direct chat needs real commits to check (MIP-3736): the purge of the team it was started
in (the team FKs are checked at COMMIT) and two departures at the same moment."""

import threading
from unittest import mock

from django.contrib.auth import get_user_model
from django.core.files.base import ContentFile
from django.core.files.storage import default_storage
from django.db import connection, transaction

from origin.models.chat.unified_models import (
    Activity,
    ActivityType,
    Channel,
    ChannelDirectPair,
    ChannelKind,
    ChannelMember,
    Message,
    MessageAttachment,
)
from origin.models.common.team_models import TeamMaster, TeamMembers
from origin.models.note.chat_note_models import ChatNoteMaster
from origin.search_engine.acl_dirty import SearchAclDirty
from origin.services import team_purge
from origin.services.team_membership import remove_team_member
from origin.tests.transaction_support import CheapFlushTransactionTestCase

User = get_user_model()


class _Base(CheapFlushTransactionTestCase):
    def setUp(self):
        super().setUp()
        self.boss = self._person("boss")
        self.writer = self._person("writer")
        self.reader = self._person("reader")
        self.host = self._team("host", self.writer, self.reader)
        self.second = self._team("second", self.writer, self.reader)

    def _person(self, name):
        return User.objects.create_user(username=name, email=f"{name}@example.com", password="x")

    def _team(self, name, *members, owner=None):
        owner = owner or self.boss
        team = TeamMaster.objects.create(
            team_name=name, team_email=f"{name}@example.com", owner=owner
        )
        for person in (owner, *members):
            TeamMembers.objects.create(team=team, attendee=person)
        return team

    def _dm(self, one, other):
        channel = Channel.objects.create(team=self.host, kind=ChannelKind.DM, title="")
        lo, hi = sorted([one.id, other.id], key=str)
        ChannelDirectPair.objects.get_or_create(
            channel=channel, defaults={"user_lo": lo, "user_hi": hi}
        )
        for person in {one, other}:
            ChannelMember.objects.create(channel=channel, user=person)
        return channel

    def _has(self, person, channel):
        return ChannelMember.objects.filter(channel=channel, user=person, is_deleted=False).exists()


class PurgeOfTheHostTeam(_Base):
    def _fill(self, channel):
        message = Message.objects.create(
            channel=channel, sender=self.writer, seq=1, body=[], body_text="kept words"
        )
        name = default_storage.save(
            f"chats/{channel.id}/messages/{message.id}/a.txt", ContentFile(b"file")
        )
        MessageAttachment.objects.create(message=message, file=name)
        Activity.objects.create(
            team=self.host,
            recipient=self.reader,
            actor=self.writer,
            activity_type=ActivityType.MENTION,
            channel=channel,
            message=message,
        )
        return message, name

    def _note(self, team, channel):
        return ChatNoteMaster.objects.create(
            team=team,
            owner=self.reader,
            title="n",
            chat_type=ChannelKind.DM,
            channel=channel,
            is_thread=False,
        )

    def _close_and_purge(self):
        for person in (self.writer, self.reader, self.boss):
            remove_team_member(self.host.team_id, person.id)
        with mock.patch("origin.services.collab_push.forget_document", return_value=True):
            outcome = team_purge.purge_team(self.host.team_id)
        self.assertTrue(outcome.purged)
        self.assertFalse(TeamMaster.objects.filter(team_id=self.host.team_id).exists())
        return outcome

    def test_a_chat_still_shared_moves_to_the_other_team_with_what_is_in_it(self):
        channel = self._dm(self.writer, self.reader)
        message, name = self._fill(channel)
        SearchAclDirty.objects.all().delete()

        outcome = self._close_and_purge()

        channel.refresh_from_db()
        self.assertEqual(channel.team_id, self.second.team_id)
        self.assertTrue(Message.objects.filter(id=message.id).exists())
        self.assertTrue(MessageAttachment.objects.filter(message=message).exists())
        self.assertTrue(default_storage.exists(name))
        self.assertEqual(Activity.objects.get(channel=channel).team_id, self.second.team_id)
        self.assertTrue(self._has(self.writer, channel) and self._has(self.reader, channel))
        self.assertEqual(outcome.counts["messages"], 0)
        self.assertTrue(SearchAclDirty.objects.filter(scope_id=str(channel.id)).exists())

    def test_the_teams_notes_on_it_go_and_the_other_teams_stay(self):
        channel = self._dm(self.writer, self.reader)
        theirs = self._note(self.host, channel)
        ours = self._note(self.second, channel)

        self._close_and_purge()

        self.assertFalse(ChatNoteMaster.objects.filter(note_id=theirs.note_id).exists())
        self.assertTrue(ChatNoteMaster.objects.filter(note_id=ours.note_id).exists())

    def test_a_chat_with_yourself_moves_too(self):
        channel = self._dm(self.writer, self.writer)

        self._close_and_purge()

        channel.refresh_from_db()
        self.assertEqual(channel.team_id, self.second.team_id)

    def test_a_chat_of_two_who_share_no_other_team_goes_with_the_team(self):
        only_host = self._person("onlyhost")
        TeamMembers.objects.create(team=self.host, attendee=only_host)
        channel = self._dm(self.writer, only_host)
        _, name = self._fill(channel)
        remove_team_member(self.host.team_id, only_host.id)

        self._close_and_purge()

        self.assertFalse(Channel.objects.filter(id=channel.id).exists())
        self.assertFalse(default_storage.exists(name))

    def test_a_closed_team_is_not_a_place_to_move_to(self):
        channel = self._dm(self.writer, self.reader)
        TeamMaster.objects.filter(pk=self.second.pk).update(is_deleted=True)

        self._close_and_purge()

        self.assertFalse(Channel.objects.filter(id=channel.id).exists())


class TwoDeparturesAtOnce(_Base):
    def test_they_cannot_each_keep_the_chat_on_the_others_membership(self):
        # Two teams with nothing in common but the two people, so only the chat can order them.
        third = self._team("third", self.writer, self.reader, owner=self._person("other"))
        channel = self._dm(self.writer, self.reader)
        remove_team_member(self.host.team_id, self.writer.id)
        first_done, let_first_commit = threading.Event(), threading.Event()
        errors = []

        def leave(team, person, *, hold):
            try:
                with transaction.atomic():
                    remove_team_member(team.team_id, person.id)
                    if hold:
                        first_done.set()
                        let_first_commit.wait(10)
            except Exception as exc:  # noqa: BLE001 - reported by the test thread
                errors.append(exc)
            finally:
                connection.close()

        first = threading.Thread(
            target=leave, args=(self.second, self.writer), kwargs={"hold": True}
        )
        other = threading.Thread(target=leave, args=(third, self.reader), kwargs={"hold": False})
        first.start()
        self.assertTrue(first_done.wait(10))
        other.start()
        # The second departure waits for the first: give it the time to get there.
        other.join(1)
        let_first_commit.set()
        first.join(10)
        other.join(10)

        self.assertEqual(errors, [])
        self.assertFalse(self._has(self.writer, channel))
        self.assertTrue(self._has(self.reader, channel))
