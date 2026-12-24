"""A direct chat of two people is listed in every team they are both on (MIP-3721).

The pair of people has one direct chat, whichever team it was started in. Here two people, `user`
and `user2`, are on two teams, `team` and `second`; the chat is started in `team`. Everything a team
shows about its chats (the list, its ids, the unread count, the badge, the Activity feed and the
unread digest) answers for it in both teams, and nobody but the two of them gets anything.
"""

import json

from django.contrib.auth import get_user_model

from origin.models.chat.unified_models import Channel, ChannelKind, ChannelMember
from origin.models.common.team_models import TeamMaster, TeamMembers
from origin.search_engine.agent.tools.base import ToolContext
from origin.services.briefing import build_briefing
from origin.services.channel_scope import can_read_chat, readable_chats_qs
from origin.services.unread_badge import unread_badge_total
from origin.tests.test_base import BaseAPITestCase

User = get_user_model()

CHANNELS = "/api/v3/channels/"
ACTIVITIES = "/api/v3/activities/"
UNREAD = "/api/v3/activities/unread/"


class SharedTeamDirectChatTests(BaseAPITestCase):
    def setUp(self):
        super().setUp()
        self.second = TeamMaster.objects.create(
            team_name="Second", team_email="second@example.com", owner=self.user
        )
        TeamMembers.objects.create(team=self.second, attendee=self.user)
        TeamMembers.objects.create(team=self.second, attendee=self.user2)
        # A colleague in both teams who is not in the chat.
        self.colleague = self._person("colleague", self.team, self.second)
        self.dm = self._start_dm(self.team, self.user, self.user2)

    def _person(self, name, *teams):
        person = User.objects.create_user(
            username=name, email=f"{name}@example.com", password="pw123456"
        )
        for team in teams:
            TeamMembers.objects.create(team=team, attendee=person)
        return person

    def _start_dm(self, team, sender, other, expect=201):
        self.authenticate(sender)
        res = self.client.post(
            CHANNELS,
            {"kind": ChannelKind.DM, "team_id": str(team.team_id), "other_user_id": str(other.id)},
            format="json",
        )
        self.assertEqual(res.status_code, expect, res.content[:300])
        return res.json()["channel"]["id"]

    def _say(self, sender, channel_id, text="hello"):
        self.authenticate(sender)
        res = self.client.post(
            f"{CHANNELS}{channel_id}/messages/",
            {"body": [{"type": "paragraph", "content": text}], "body_text": text},
            format="json",
        )
        self.assertEqual(res.status_code, 201, res.content[:300])
        return res.json()["id"]

    def _rows(self, person, team, **query):
        self.authenticate(person)
        res = self.client.get(CHANNELS, {"team_id": str(team.team_id), **query})
        self.assertEqual(res.status_code, 200, res.content[:300])
        return {row["id"]: row for row in res.json()["channels"]}

    def _ids(self, person, team):
        self.authenticate(person)
        res = self.client.get(f"{CHANNELS}ids/", {"team_id": str(team.team_id)})
        self.assertEqual(res.status_code, 200, res.content[:300])
        return {row["id"] for row in res.json()["channels"]}

    def _feed(self, person, team, **query):
        self.authenticate(person)
        res = self.client.get(ACTIVITIES, {"team_id": str(team.team_id), **query})
        self.assertEqual(res.status_code, 200, res.content[:300])
        return res.json()

    def _digest(self, person, team):
        self.authenticate(person)
        res = self.client.get(UNREAD, {"team_id": str(team.team_id)})
        self.assertEqual(res.status_code, 200, res.content[:300])
        return res.json()

    # -- the list ---------------------------------------------------------------------------

    def test_both_people_find_it_in_both_teams(self):
        for person in (self.user, self.user2):
            for team in (self.team, self.second):
                with self.subTest(person=person.username, team=team.team_name):
                    self.assertIn(self.dm, self._rows(person, team))
                    self.assertIn(self.dm, self._ids(person, team))

    def test_its_row_names_no_other_team(self):
        # `hostTeamName` marks somebody else's room; a direct chat is its two people's.
        for team in (self.team, self.second):
            with self.subTest(team=team.team_name):
                self.assertIsNone(self._rows(self.user, team)[self.dm]["hostTeamName"])

    def test_starting_it_in_the_second_team_answers_with_a_listed_chat(self):
        again = self._start_dm(self.second, self.user2, self.user, expect=200)

        self.assertEqual(again, self.dm)
        self.assertIn(self.dm, self._rows(self.user2, self.second))

    def test_a_chat_with_yourself_is_in_each_of_your_teams(self):
        own = self._start_dm(self.team, self.user, self.user)

        self.assertIn(own, self._rows(self.user, self.team))
        self.assertIn(own, self._rows(self.user, self.second))
        self.assertNotIn(own, self._rows(self.user2, self.second))

    def test_the_team_must_hold_both_people(self):
        only_here = self._person("onlyhere", self.team)
        theirs = self._start_dm(self.team, self.user, only_here)

        self.assertIn(theirs, self._rows(self.user, self.team))
        self.assertNotIn(theirs, self._rows(self.user, self.second))
        self.assertNotIn(theirs, self._ids(self.user, self.second))

    def test_it_leaves_the_second_team_with_either_person(self):
        row = TeamMembers.objects.get(team=self.second, attendee=self.user2)
        row.is_deleted = True
        row.save(update_fields=["is_deleted"])

        self.assertNotIn(self.dm, self._rows(self.user, self.second))
        # The person who is not on the team gets nothing by naming it.
        self.assertEqual(self._rows(self.user2, self.second), {})
        self.assertIn(self.dm, self._rows(self.user, self.team))

    def test_the_owner_of_a_team_is_on_it_without_a_member_row(self):
        TeamMembers.objects.filter(team=self.second, attendee=self.user).delete()

        self.assertIn(self.dm, self._rows(self.user, self.second))
        self.assertIn(self.dm, self._rows(self.user2, self.second))

    def test_a_deleted_team_takes_nothing_in(self):
        self.second.is_deleted = True
        self.second.save(update_fields=["is_deleted"])

        self.assertNotIn(self.dm, self._rows(self.user, self.second))

    def test_nobody_else_sees_it_in_either_team(self):
        for team in (self.team, self.second):
            with self.subTest(team=team.team_name):
                self.assertNotIn(self.dm, self._rows(self.colleague, team))
                self.assertNotIn(self.dm, self._ids(self.colleague, team))

    def test_a_team_you_are_not_on_still_yields_nothing(self):
        foreign = TeamMaster.objects.create(
            team_name="Foreign", team_email="foreign@example.com", owner=self.colleague
        )
        TeamMembers.objects.create(team=foreign, attendee=self.user2)

        self.assertEqual(self._rows(self.user, foreign), {})

    def test_group_chats_stay_in_their_own_team(self):
        group = Channel.objects.create(team=self.team, kind=ChannelKind.GM, title="two of us")
        several = Channel.objects.create(team=self.team, kind=ChannelKind.MDM, title="")
        for channel in (group, several):
            for person in (self.user, self.user2):
                ChannelMember.objects.create(channel=channel, user=person)

        listed = self._rows(self.user, self.second)

        self.assertNotIn(str(group.id), listed)
        self.assertNotIn(str(several.id), listed)

    def test_a_removed_chat_stays_removed_in_both_teams(self):
        self.authenticate(self.user)
        res = self.client.post(f"{CHANNELS}{self.dm}/hide/", {}, format="json")
        self.assertEqual(res.status_code, 204, res.content[:300])

        self.assertNotIn(self.dm, self._rows(self.user, self.team))
        self.assertNotIn(self.dm, self._rows(self.user, self.second))
        self.assertIn(self.dm, self._rows(self.user, self.second, include_hidden=1))

    # -- unread -------------------------------------------------------------------------------

    def test_an_unread_message_counts_in_both_teams_until_it_is_read(self):
        message = self._say(self.user2, self.dm)

        for team in (self.team, self.second):
            with self.subTest(team=team.team_name):
                self.assertEqual(self._rows(self.user, team)[self.dm]["unreadCount"], 1)
                self.assertEqual(unread_badge_total(self.user.id, team.team_id), 1)
        # Across all teams it is one chat, counted once.
        self.assertEqual(unread_badge_total(self.user.id), 1)

        self.authenticate(self.user)
        res = self.client.put(
            f"{CHANNELS}{self.dm}/read_cursor/",
            {"last_read_message_id": message},
            format="json",
        )
        self.assertEqual(res.status_code, 200, res.content[:300])

        for team in (self.team, self.second):
            with self.subTest(team=team.team_name, read=True):
                self.assertEqual(self._rows(self.user, team)[self.dm]["unreadCount"], 0)
                self.assertEqual(unread_badge_total(self.user.id, team.team_id), 0)
                self.assertEqual(self._feed(self.user, team, read_state=1)["unread_ids"], [])

    # -- the Activity feed and the unread digest ------------------------------------------------

    def test_its_activity_is_in_both_teams_feeds_as_that_teams_row(self):
        message = self._say(self.user2, self.dm)

        for team in (self.team, self.second):
            with self.subTest(team=team.team_name):
                rows = self._feed(self.user, team)["activities"]
                self.assertEqual([r["messageId"] for r in rows], [message])
                # The client keeps one team's feed: the row says it is in this one.
                self.assertEqual(rows[0]["teamId"], str(team.team_id))
        self.assertEqual(self._feed(self.colleague, self.second)["activities"], [])

    def test_a_row_of_it_that_is_lost_is_taken_off_the_second_team_too(self):
        self._say(self.user2, self.dm)
        row_id = self._feed(self.user, self.second)["activities"][0]["id"]
        ChannelMember.objects.filter(channel_id=self.dm, user=self.user).update(is_deleted=True)

        answer = self._feed(self.user, self.second)

        self.assertEqual(answer["activities"], [])
        self.assertEqual(answer["tombstones"], [row_id])

    def test_the_unread_digest_of_each_team_has_it(self):
        self._say(self.user2, self.dm)

        for team in (self.team, self.second):
            with self.subTest(team=team.team_name):
                answer = self._digest(self.user, team)
                self.assertEqual(answer["stats"]["unread"], 1)
                self.assertEqual(answer["items"][0]["chat_id"], self.dm)
        self.assertEqual(self._digest(self.colleague, self.second)["stats"]["unread"], 0)

    def test_a_chat_of_one_team_stays_out_of_the_other_feed(self):
        group = Channel.objects.create(team=self.team, kind=ChannelKind.GM, title="group")
        for person in (self.user, self.user2):
            ChannelMember.objects.create(channel=group, user=person)
        message = self._say(self.user2, str(group.id))

        first = self._feed(self.user, self.team)["activities"]
        self.assertEqual([r["messageId"] for r in first], [message])
        self.assertEqual(self._feed(self.user, self.second)["activities"], [])

    # -- the one rule for reading a chat in a team ------------------------------------------------

    def test_a_mention_in_it_is_in_the_briefing_of_both_teams(self):
        self.authenticate(self.user2)
        mention = [{"type": "mention", "props": {"userId": str(self.user.id), "user": "testuser"}}]
        res = self.client.post(
            f"{CHANNELS}{self.dm}/messages/",
            {"body": [{"type": "paragraph", "content": mention}], "body_text": "@testuser look"},
            format="json",
        )
        self.assertEqual(res.status_code, 201, res.content[:300])
        message = res.json()["id"]

        for team in (self.team, self.second):
            with self.subTest(team=team.team_name):
                briefing = build_briefing(
                    ToolContext(team_id=str(team.team_id), user_id=str(self.user.id))
                )
                self.assertIn(message, json.dumps(briefing, default=str))

    def test_it_can_be_read_in_both_teams_by_its_two_people_only(self):
        channel = Channel.objects.get(id=self.dm)

        self.assertTrue(can_read_chat(channel, str(self.second.team_id), self.user.id))
        self.assertTrue(can_read_chat(channel, str(self.second.team_id), self.user2.id))
        self.assertFalse(can_read_chat(channel, str(self.second.team_id), self.colleague.id))

    def test_the_list_takes_the_objects_as_well_as_their_ids(self):
        self.assertIn(
            self.dm,
            {
                str(pk)
                for pk in readable_chats_qs(self.second, self.user).values_list("id", flat=True)
            },
        )

    def test_no_user_reads_nothing(self):
        for nobody in ("", None):
            with self.subTest(nobody=nobody):
                self.assertFalse(readable_chats_qs(str(self.second.team_id), nobody).exists())
