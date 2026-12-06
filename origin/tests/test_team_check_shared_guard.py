"""Chat-create, the channel directory, channel join, team emoji and the mention picker
use the shared team guard: a live team, owned or joined.

Two cases answer differently from the old per-view check: a team owner who has no
membership row is allowed, and a team that is deleted answers 404 even for a member.
"""

from django.contrib.auth import get_user_model
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import override_settings

from origin.models.chat.unified_models import Channel, ChannelKind
from origin.models.common.team_emoji_models import TeamEmojiMaster
from origin.models.common.team_models import TeamMembers
from origin.tests.test_base import BaseAPITestCase
from origin.tests.test_team_emoji_views import _MEDIA_ROOT, GIF_BYTES

User = get_user_model()

CHANNELS = "/api/v3/channels/"
DIRECTORY = "/api/v3/channels/directory/"
EMOJI = "/api/v2/team-emoji/"
PICKER = "/api/v3/search/teamMembersAndGroups/"


def _gif():
    return SimpleUploadedFile("party.gif", GIF_BYTES, content_type="image/gif")


@override_settings(MEDIA_ROOT=_MEDIA_ROOT)
class SharedTeamGuardTests(BaseAPITestCase):
    def setUp(self):
        super().setUp()
        self.team_id = str(self.team.team_id)
        self.chat = Channel.objects.create(
            team=self.team, kind=ChannelKind.GM, title="Open", owner=self.user
        )
        self.emoji = TeamEmojiMaster.objects.create(
            team=self.team, name="owned", created_by=self.user, image="team_emoji/x.gif"
        )

    # -- the two situations --------------------------------------------

    def _owner_without_a_row(self):
        TeamMembers.objects.filter(team=self.team, attendee=self.user).delete()
        self.authenticate(self.user)

    def _deleted_team(self):
        self.team.is_deleted = True
        self.team.save(update_fields=["is_deleted"])
        self.authenticate(self.user2)

    # -- requests ---------------------------------------------------------

    def _create_chat(self):
        return self.client.post(
            CHANNELS,
            {"kind": ChannelKind.GM, "team_id": self.team_id, "title": "New"},
            format="json",
        )

    def _directory(self):
        return self.client.get(DIRECTORY, {"team_id": self.team_id})

    def _join(self):
        return self.client.post(f"{CHANNELS}{self.chat.id}/join/", {}, format="json")

    def _emoji_list(self):
        return self.client.get(EMOJI, {"team_id": self.team_id})

    def _emoji_upload(self):
        return self.client.post(
            EMOJI, {"team_id": self.team_id, "name": "fresh", "file": _gif()}, format="multipart"
        )

    def _emoji_delete(self):
        return self.client.delete(EMOJI, {"emoji_id": str(self.emoji.emoji_id)}, format="multipart")

    def _picker(self):
        return self.client.get(PICKER, {"team_id": self.team_id})

    ROUTES = (
        ("create_chat", (200, 201)),
        ("directory", (200,)),
        ("join", (200, 201)),
        ("emoji_list", (200,)),
        ("emoji_upload", (201,)),
        ("emoji_delete", (204,)),
        ("picker", (200,)),
    )

    def test_an_owner_without_a_membership_row_is_allowed_on_every_route(self):
        for route, allowed in self.ROUTES:
            with self.subTest(route=route):
                self._owner_without_a_row()
                res = getattr(self, f"_{route}")()
                self.assertIn(res.status_code, allowed, res.content[:300])

    def test_a_deleted_team_answers_404_on_every_route(self):
        for route, _allowed in self.ROUTES:
            with self.subTest(route=route):
                self._deleted_team()
                res = getattr(self, f"_{route}")()
                self.assertEqual(res.status_code, 404, res.content[:300])
                self.team.is_deleted = False
                self.team.save(update_fields=["is_deleted"])

    def test_an_outsider_is_still_refused_on_every_route(self):
        stranger = User.objects.create_user(
            username="stranger", email="stranger@example.com", password="strangerpass123"
        )
        for route, _allowed in self.ROUTES:
            with self.subTest(route=route):
                self.authenticate(stranger)
                self.assertEqual(getattr(self, f"_{route}")().status_code, 404)
