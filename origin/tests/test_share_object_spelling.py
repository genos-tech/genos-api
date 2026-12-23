"""A share reads its ids in any spelling, and offers and accepts only a live object (MIP-3475)."""

from origin.models.chat.unified_models import Channel, ChannelKind, ChannelMember
from origin.models.common.team_models import ExternalGrant, ShareStatus
from origin.services import external_grants
from origin.services.channel_delete import HARD, SOFT, delete_group_chat
from origin.services.channel_restore import restore_group_chat
from origin.tests.cross_team_fixtures import CrossTeamTestCase
from origin.tests.test_share_writes_recheck import Base as RaceBase

CHANNEL = ExternalGrant.ObjectType.CHANNEL
PROJECT = ExternalGrant.ObjectType.PROJECT


class Base(CrossTeamTestCase):
    def setUp(self):
        super().setUp()
        self.connect_a_and_b()
        self.chat = Channel.objects.create(
            team=self.team_a,
            kind=ChannelKind.GM,
            title="Joint",
            is_private=True,
            is_external=True,
            owner=self.a_owner,
        )
        ChannelMember.objects.create(channel=self.chat, user=self.a_owner, role="owner")

    def _offer(self, object_type, object_id):
        return external_grants.offer_grant(
            owner_team_id=self.team_a.team_id,
            guest_team_id=self.team_b.team_id,
            object_type=object_type,
            object_id=object_id,
            role_ceiling="editor",
            actor=self.a_owner,
        )

    def _shares(self, **params):
        self.authenticate(self.a_owner)
        response = self.client.get(
            "/api/v2/team/share/", {"team_id": str(self.team_a.team_id), **params}
        )
        self.assertEqual(response.status_code, 200, response.data)
        return response.data["shares"]


class ObjectIdSpellingTests(Base):
    def test_a_share_is_stored_under_one_spelling(self):
        cases = (
            (CHANNEL, str(self.chat.id).upper(), str(self.chat.id)),
            (PROJECT, f" 0{self.project.project_id}", str(self.project.project_id)),
        )
        for object_type, sent, stored in cases:
            with self.subTest(sent=sent):
                grant = self._offer(object_type, sent)
                self.assertEqual(grant.object_id, stored)

    def test_a_host_team_id_in_another_spelling_can_offer(self):
        grant = external_grants.offer_grant(
            owner_team_id=str(self.team_a.team_id).upper(),
            guest_team_id=self.team_b.team_id,
            object_type=CHANNEL,
            object_id=self.chat.id,
            role_ceiling="editor",
            actor=self.a_owner,
        )

        self.assertEqual(grant.status, ShareStatus.PENDING)

    def test_the_list_reads_a_project_id_with_or_without_the_type(self):
        self._offer(PROJECT, self.project.project_id)
        spelled = f"0{self.project.project_id}"

        self.assertEqual(len(self._shares(object_id=spelled)), 1)
        self.assertEqual(len(self._shares(object_type=PROJECT, object_id=spelled)), 1)

    def test_the_chat_lists_a_share_offered_in_another_spelling(self):
        self._offer(CHANNEL, self.chat.id.hex)

        shares = external_grants.visible_shares_for_object(CHANNEL, self.chat.id, self.a_owner)

        self.assertEqual([s["status"] for s in shares], [ShareStatus.PENDING])
        self.assertTrue(external_grants.externally_shared(CHANNEL, self.chat.id))

    def test_a_question_in_another_spelling_finds_the_share(self):
        self._offer(CHANNEL, self.chat.id)
        upper = str(self.chat.id).upper()

        self.assertTrue(external_grants.externally_shared(CHANNEL, upper))
        self.assertEqual(
            len(external_grants.visible_shares_for_object(CHANNEL, upper, self.a_owner)), 1
        )
        self.assertTrue(external_grants.may_read_object_shares(CHANNEL, upper, self.b_owner))
        self.assertEqual(len(self._shares(object_type=CHANNEL, object_id=upper)), 1)
        self.assertEqual(len(self._shares(object_id=upper)), 1)
        response = self.client.get(
            "/api/v2/team/notice/", {"object_type": CHANNEL, "object_id": upper}
        )
        self.assertEqual(len(response.data["notices"]), 1, response.data)

    def test_offering_again_reuses_a_row_stored_in_another_spelling(self):
        for answered in (False, True):
            with self.subTest(answered=answered):
                ExternalGrant.objects.all().delete()
                grant = self._offer(CHANNEL, self.chat.id)
                if answered:
                    external_grants.respond_to_grant(grant, self.b_owner, accept=True)
                ExternalGrant.objects.filter(pk=grant.pk).update(
                    object_id=str(self.chat.id).upper()
                )

                again = self._offer(CHANNEL, self.chat.id)

                self.assertEqual(again.pk, grant.pk)
                self.assertEqual(
                    list(ExternalGrant.objects.values_list("object_id", flat=True)),
                    [str(self.chat.id)],
                )

    def test_a_row_stored_in_another_spelling_is_still_listed_for_the_guest(self):
        grant = self._offer(CHANNEL, self.chat.id)
        external_grants.respond_to_grant(grant, self.b_owner, accept=True)
        ExternalGrant.objects.filter(pk=grant.pk).update(object_id=str(self.chat.id).upper())

        reached = external_grants.external_objects_for_member(
            CHANNEL, self.team_b.team_id, self.b_owner.id
        )

        self.assertEqual(list(reached), [str(self.chat.id)])


class LiveObjectAtAcceptTests(Base):
    def _refused(self, grant):
        with self.assertRaisesMessage(external_grants.ExternalGrantError, "not_found"):
            external_grants.respond_to_grant(grant, self.b_owner, accept=True)
        grant.refresh_from_db()
        self.assertEqual(grant.status, ShareStatus.PENDING)

    def test_a_deleted_chat_cannot_be_accepted_until_it_is_restored(self):
        grant = self._offer(CHANNEL, self.chat.id)
        delete_group_chat(self.chat, mode=SOFT)

        self._refused(grant)
        self.assertFalse(
            ChannelMember.objects.filter(channel=self.chat, user=self.b_owner).exists()
        )

        restore_group_chat(self.chat)
        external_grants.respond_to_grant(grant, self.b_owner, accept=True)
        self.assertEqual(grant.status, ShareStatus.ACTIVE)

    def test_a_deleted_project_cannot_be_accepted(self):
        grant = self._offer(PROJECT, self.project.project_id)
        self.project.is_deleted = True
        self.project.save(update_fields=["is_deleted"])

        self._refused(grant)

    def test_a_deleted_chat_s_offer_can_still_be_declined(self):
        grant = self._offer(CHANNEL, self.chat.id)
        delete_group_chat(self.chat, mode=SOFT)

        external_grants.respond_to_grant(grant, self.b_owner, accept=False)

        self.assertEqual(grant.status, ShareStatus.DECLINED)


class TeamIdSpellingTests(Base):
    def test_the_connection_view_names_the_other_team(self):
        self.authenticate(self.a_owner)
        for spelled in (str(self.team_a.team_id).upper(), self.team_a.team_id.hex):
            with self.subTest(spelled=spelled):
                response = self.client.get("/api/v2/team/connection/", {"team_id": spelled})
                row = response.data["connections"][0]
                self.assertEqual(row["teamId"], str(self.team_b.team_id))
                self.assertEqual(row["teamName"], self.team_b.team_name)
                self.assertEqual(row["direction"], "outgoing")

    def test_the_share_list_names_the_side_and_the_other_team(self):
        self._offer(CHANNEL, self.chat.id)

        row = self._shares(team_id=str(self.team_a.team_id).upper())[0]

        self.assertEqual(row["side"], "given")
        self.assertEqual(row["teamId"], str(self.team_b.team_id))


class OfferDuringPermanentDeleteTests(RaceBase):
    def setUp(self):
        super().setUp()
        self._connect()
        self.chat = Channel.objects.create(
            team=self.team_a, kind=ChannelKind.GM, title="Joint", owner=self.a_owner
        )
        ChannelMember.objects.create(channel=self.chat, user=self.a_owner, role="owner")

    def _assert_nothing_left(self):
        self.assertFalse(Channel.objects.filter(pk=self.chat.pk).exists())
        self.assertFalse(
            ExternalGrant.objects.exclude(status=ShareStatus.REVOKED).exists(),
            list(ExternalGrant.objects.values_list("object_id", "status")),
        )

    def test_an_offer_that_arrives_during_the_delete_is_refused(self):
        from origin.services import channel_delete

        chat_id = self.chat.id
        with self.during(
            channel_delete,
            "_hard_delete",
            lambda: self._offer("channel", chat_id),
        ) as errors:
            delete_group_chat(self.chat, mode=HARD)

        self.assertEqual([getattr(e, "code", e) for e in errors], ["bad_object"])
        self._assert_nothing_left()

    def test_a_delete_that_arrives_during_the_offer_ends_it(self):
        chat = Channel.objects.get(pk=self.chat.pk)
        with self.during(
            external_grants,
            "_resolve_object_team",
            lambda: delete_group_chat(chat, mode=HARD),
            call=2,
        ) as errors:
            self._offer("channel", self.chat.id)

        self.assertEqual(errors, [])
        self._assert_nothing_left()
