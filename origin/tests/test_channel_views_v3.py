"""Tests for the v3 unified-channel endpoints — covers
`ChannelDetailView.patch` owner-transfer + `ChannelProfileImageView`
avatar upload (added in this and the previous batch).

The base test class (`BaseAPITestCase`) gives us:
  - self.user      → primary user (channel owner by default in our setUp)
  - self.user2     → secondary member
  - self.team      → team both users belong to
  - self.client    → APIClient, authenticate via `self.authenticate(user)`

We create a fresh GM channel per test so each suite's assertions stay
focused on the view under test, not the create view.
"""

import uuid

from django.contrib.auth import get_user_model
from django.core.files.uploadedfile import SimpleUploadedFile
from django.urls import reverse
from django.utils import timezone
from rest_framework import status

from origin.models.chat.unified_models import Channel, ChannelKind, ChannelMember
from origin.tests.test_base import BaseAPITestCase

User = get_user_model()


class ChannelDetailViewPatchOwnerTransferTests(BaseAPITestCase):
    def setUp(self):
        super().setUp()
        # GM owned by self.user, with self.user2 as a regular member.
        # We use GM because DM/PM patches are rejected for non-metadata
        # reasons and would short-circuit before the owner-transfer
        # branch runs.
        self.channel = Channel.objects.create(
            team=self.team,
            kind=ChannelKind.GM,
            title="Owner Transfer Test GM",
            owner=self.user,
        )
        ChannelMember.objects.create(
            channel=self.channel,
            user=self.user,
            role="owner",
        )
        ChannelMember.objects.create(
            channel=self.channel,
            user=self.user2,
            role="member",
        )
        self.url = reverse("v3_channel_detail", args=[self.channel.id])

    # ----- happy path --------------------------------------------------

    def test_owner_can_transfer_to_existing_member(self):
        """Owner transfers to a current member → channel.owner flips,
        roles swap, response carries the new ownerId."""
        self.authenticate()
        resp = self.client.patch(
            self.url,
            {"owner_user_id": str(self.user2.id)},
            format="json",
        )
        self.assertEqual(resp.status_code, status.HTTP_200_OK)
        self.assertEqual(resp.data["channel"]["ownerId"], str(self.user2.id))

        self.channel.refresh_from_db()
        self.assertEqual(str(self.channel.owner_id), str(self.user2.id))

        # Both memberships should now reflect the new roles.
        prev_owner_role = ChannelMember.objects.get(
            channel=self.channel,
            user=self.user,
        ).role
        new_owner_role = ChannelMember.objects.get(
            channel=self.channel,
            user=self.user2,
        ).role
        self.assertEqual(prev_owner_role, "member")
        self.assertEqual(new_owner_role, "owner")

    def test_transfer_can_be_combined_with_rename(self):
        """Patching `title` + `owner_user_id` in one request applies
        both atomically."""
        self.authenticate()
        resp = self.client.patch(
            self.url,
            {"title": "Renamed GM", "owner_user_id": str(self.user2.id)},
            format="json",
        )
        self.assertEqual(resp.status_code, status.HTTP_200_OK)
        self.channel.refresh_from_db()
        self.assertEqual(self.channel.title, "Renamed GM")
        self.assertEqual(str(self.channel.owner_id), str(self.user2.id))

    # ----- authorization ----------------------------------------------

    def test_non_owner_cannot_transfer_ownership(self):
        """A regular member calling the patch endpoint must be rejected
        before any owner check runs."""
        self.authenticate(self.user2)
        resp = self.client.patch(
            self.url,
            {"owner_user_id": str(self.user.id)},
            format="json",
        )
        self.assertEqual(resp.status_code, status.HTTP_403_FORBIDDEN)
        self.channel.refresh_from_db()
        # Owner should not have changed.
        self.assertEqual(str(self.channel.owner_id), str(self.user.id))

    # ----- validation -------------------------------------------------

    def test_empty_owner_user_id_rejected(self):
        self.authenticate()
        resp = self.client.patch(
            self.url,
            {"owner_user_id": ""},
            format="json",
        )
        self.assertEqual(resp.status_code, status.HTTP_400_BAD_REQUEST)

    def test_transfer_to_self_rejected(self):
        """Transferring to the requester is a no-op that wastes a write
        — surface it as 400 so the UI can hide the action."""
        self.authenticate()
        resp = self.client.patch(
            self.url,
            {"owner_user_id": str(self.user.id)},
            format="json",
        )
        self.assertEqual(resp.status_code, status.HTTP_400_BAD_REQUEST)

    def test_target_user_must_exist(self):
        self.authenticate()
        resp = self.client.patch(
            self.url,
            {"owner_user_id": "00000000-0000-0000-0000-000000000000"},
            format="json",
        )
        self.assertEqual(resp.status_code, status.HTTP_404_NOT_FOUND)

    def test_target_user_must_be_current_member(self):
        """A user who exists but isn't on the channel can't receive
        ownership — caller must add-member first."""
        self.authenticate()
        # Soft-delete user2's membership so they're no longer "current".
        ChannelMember.objects.filter(
            channel=self.channel,
            user=self.user2,
        ).update(is_deleted=True)
        resp = self.client.patch(
            self.url,
            {"owner_user_id": str(self.user2.id)},
            format="json",
        )
        self.assertEqual(resp.status_code, status.HTTP_400_BAD_REQUEST)


class ChannelDetailViewPatchPmTitleTests(BaseAPITestCase):
    """Title-only PM patch — delegates to the project rename so the PM
    channel keeps mirroring `ProjectMaster.project_name` and the sockets
    proxy can broadcast `channel.updated` for a project rename exactly
    like it does for a GM rename."""

    def setUp(self):
        super().setUp()
        from origin.models.project.prj_models import ProjectMaster, ProjectMembers

        # ProjectMaster post_save auto-creates the PM channel (signal);
        # ProjectMembers post_save creates the ChannelMember rows that
        # `_get_channel_for_user` requires.
        self.project = ProjectMaster.objects.create(
            team=self.team, project_name="Old Project Name", owner=self.user
        )
        ProjectMembers.objects.create(team=self.team, project=self.project, attendee=self.user)
        ProjectMembers.objects.create(team=self.team, project=self.project, attendee=self.user2)
        self.channel = Channel.objects.get(project=self.project, kind=ChannelKind.PM)
        self.url = reverse("v3_channel_detail", args=[self.channel.id])

    def test_project_owner_can_rename_via_pm_title_patch(self):
        """Renames the PROJECT; the signal mirrors the new name onto the
        channel and the response carries the refreshed title."""
        self.authenticate()
        resp = self.client.patch(self.url, {"title": "New Project Name"}, format="json")
        self.assertEqual(resp.status_code, status.HTTP_200_OK)
        self.assertEqual(resp.data["channel"]["title"], "New Project Name")
        self.project.refresh_from_db()
        self.assertEqual(self.project.project_name, "New Project Name")
        self.channel.refresh_from_db()
        self.assertEqual(self.channel.title, "New Project Name")

    def test_an_editor_renames_it_and_the_chat_follows(self):
        self.project.project_members.filter(attendee=self.user2).update(member_role="editor")
        self.authenticate(self.user2)
        resp = self.client.patch(self.url, {"title": "Named by an editor"}, format="json")
        self.assertEqual(resp.status_code, status.HTTP_200_OK)
        # What the sockets service sends to everyone in the chat.
        self.assertEqual(resp.data["channel"]["title"], "Named by an editor")
        self.project.refresh_from_db()
        self.assertEqual(self.project.project_name, "Named by an editor")
        self.assertEqual(self.project.owner_id, self.user.id)

    def test_a_viewer_and_a_guest_cannot_rename(self):
        self.authenticate(self.user2)
        for role in ("viewer", "guest"):
            self.project.project_members.filter(attendee=self.user2).update(member_role=role)
            resp = self.client.patch(self.url, {"title": "Hijacked"}, format="json")
            self.assertEqual(resp.status_code, status.HTTP_403_FORBIDDEN, role)
        self.project.refresh_from_db()
        self.assertEqual(self.project.project_name, "Old Project Name")

    def test_an_archived_project_keeps_its_name(self):
        type(self.project).objects.filter(pk=self.project.pk).update(archived_at=timezone.now())
        self.authenticate()
        resp = self.client.patch(self.url, {"title": "Too late"}, format="json")
        self.assertEqual(resp.status_code, status.HTTP_409_CONFLICT)
        self.project.refresh_from_db()
        self.assertEqual(self.project.project_name, "Old Project Name")

    def test_name_collision_within_team_is_409(self):
        from origin.models.project.prj_models import ProjectMaster

        ProjectMaster.objects.create(team=self.team, project_name="Taken Name", owner=self.user)
        self.authenticate()
        resp = self.client.patch(self.url, {"title": "Taken Name"}, format="json")
        self.assertEqual(resp.status_code, status.HTTP_409_CONFLICT)

    def test_empty_title_rejected(self):
        self.authenticate()
        resp = self.client.patch(self.url, {"title": "   "}, format="json")
        self.assertEqual(resp.status_code, status.HTTP_400_BAD_REQUEST)

    def test_non_title_fields_still_rejected_for_pm(self):
        """Avatar/visibility/owner on a PM channel keep the 'edit the
        project instead' contract — only `title` is delegated."""
        self.authenticate()
        for body in (
            {"profile_image_url": "x.png"},
            {"is_private": True},
            {"owner_user_id": str(self.user2.id)},
            {"title": "Combined", "is_private": True},
        ):
            resp = self.client.patch(self.url, body, format="json")
            self.assertEqual(resp.status_code, status.HTTP_400_BAD_REQUEST, body)
        self.project.refresh_from_db()
        self.assertEqual(self.project.project_name, "Old Project Name")


class ChannelProfileImageViewTests(BaseAPITestCase):
    """PUT /api/v3/channels/{id}/profile/image/.

    Mirrors the legacy `TeamProfileImageView` / `UserProfileImageView`
    contract on a v3 Channel. Owner-only, GM/MDM-only, returns the
    serialized channel with `profileImageUrl` populated.
    """

    def setUp(self):
        super().setUp()
        self.channel = Channel.objects.create(
            team=self.team,
            kind=ChannelKind.GM,
            title="Avatar Upload Test GM",
            owner=self.user,
        )
        ChannelMember.objects.create(
            channel=self.channel,
            user=self.user,
            role="owner",
        )
        ChannelMember.objects.create(
            channel=self.channel,
            user=self.user2,
            role="member",
        )
        self.url = reverse("v3_channel_profile_image", args=[self.channel.id])

    def _fake_image(self, name="avatar.png"):
        """A 1x1 transparent PNG byte string — enough for the FileField
        to accept and Django's storage layer to write."""
        png = (
            b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR"
            b"\x00\x00\x00\x01\x00\x00\x00\x01\x08\x06\x00\x00\x00\x1f\x15\xc4\x89"
            b"\x00\x00\x00\rIDATx\x9cc\x00\x01\x00\x00\x05\x00\x01\r\n-\xb4\x00\x00\x00\x00IEND\xaeB`\x82"
        )
        return SimpleUploadedFile(name, png, content_type="image/png")

    # ----- happy path --------------------------------------------------

    def test_owner_can_upload_avatar(self):
        self.authenticate()
        resp = self.client.put(
            self.url,
            {"profile_image": self._fake_image()},
            format="multipart",
        )
        self.assertEqual(resp.status_code, status.HTTP_200_OK)
        self.assertTrue(resp.data["channel"]["profileImageUrl"])
        self.channel.refresh_from_db()
        # FileField + URL field both populated, URL matches stored path.
        self.assertTrue(self.channel.profile_image_file)
        self.assertEqual(self.channel.profile_image_url, self.channel.profile_image_file.name)
        self.assertTrue(self.channel.profile_image_url.startswith("channel_profiles/"))

    # ----- authorization ----------------------------------------------

    def test_non_owner_cannot_upload_avatar(self):
        self.authenticate(self.user2)
        resp = self.client.put(
            self.url,
            {"profile_image": self._fake_image()},
            format="multipart",
        )
        self.assertEqual(resp.status_code, status.HTTP_403_FORBIDDEN)

    # ----- validation -------------------------------------------------

    def test_missing_profile_image_rejected(self):
        self.authenticate()
        resp = self.client.put(self.url, {}, format="multipart")
        self.assertEqual(resp.status_code, status.HTTP_400_BAD_REQUEST)

    def test_dm_channel_rejected(self):
        """DM avatars are meaningless — the partner's user avatar IS
        the channel's display. Reject the upload before any file work."""
        dm = Channel.objects.create(
            team=self.team,
            kind=ChannelKind.DM,
            owner=self.user,
        )
        ChannelMember.objects.create(channel=dm, user=self.user, role="owner")
        ChannelMember.objects.create(channel=dm, user=self.user2, role="member")
        dm_url = reverse("v3_channel_profile_image", args=[dm.id])
        self.authenticate()
        resp = self.client.put(
            dm_url,
            {"profile_image": self._fake_image()},
            format="multipart",
        )
        self.assertEqual(resp.status_code, status.HTTP_400_BAD_REQUEST)


class ChannelInlineUploadViewTests(BaseAPITestCase):
    """POST /api/v3/channels/{id}/uploads/.

    The returned URL is persisted verbatim into Message.body, so its scheme
    matters: behind a TLS-terminating proxy `request.scheme` is "http" even
    though the public origin is "https", and an http:// URL is later blocked
    as Mixed Content by the https SPA (download fails, image warns). The view
    trusts `X-Forwarded-Proto` to stamp the correct scheme.
    """

    def setUp(self):
        super().setUp()
        self.channel = Channel.objects.create(
            team=self.team,
            kind=ChannelKind.GM,
            title="Inline Upload Test GM",
            owner=self.user,
        )
        ChannelMember.objects.create(channel=self.channel, user=self.user, role="owner")
        self.url = reverse("v3_channel_inline_upload", args=[self.channel.id])

    def _file(self, name="note.txt"):
        return SimpleUploadedFile(name, b"hello", content_type="text/plain")

    def test_forwarded_proto_https_yields_https_url(self):
        self.authenticate()
        resp = self.client.post(
            self.url,
            {"file": self._file()},
            format="multipart",
            HTTP_X_FORWARDED_PROTO="https",
        )
        self.assertEqual(resp.status_code, status.HTTP_201_CREATED)
        self.assertTrue(
            resp.data["url"].startswith("https://"),
            f"expected https URL, got {resp.data['url']}",
        )

    def test_no_forwarded_proto_leaves_scheme_untouched(self):
        # Without the proxy header the test request stays http — the fix must
        # not force https blindly (would break local-dev http://localhost).
        self.authenticate()
        resp = self.client.post(self.url, {"file": self._file()}, format="multipart")
        self.assertEqual(resp.status_code, status.HTTP_201_CREATED)
        self.assertTrue(resp.data["url"].startswith("http://"))


class ChannelJoinViewTests(BaseAPITestCase):
    """`POST /api/v3/channels/{id}/join/` — self-service join for a PUBLIC
    GM. See `ChannelJoinView` for the rules under test:

      - a team member can self-join an open GM (idempotent, re-activates);
      - private GM → 403, non-GM → 400;
      - a non-team-member (or unknown channel) → 404 (no existence leak).
    """

    def setUp(self):
        super().setUp()
        # A PUBLIC GM owned by self.user. self.user2 is a team member but
        # NOT a channel member yet — the canonical self-join candidate.
        self.gm = Channel.objects.create(
            team=self.team,
            kind=ChannelKind.GM,
            title="Public Join Test GM",
            is_private=False,
            owner=self.user,
        )
        ChannelMember.objects.create(channel=self.gm, user=self.user, role="owner")
        self.url = reverse("v3_channel_join", args=[self.gm.id])

    # ----- happy path --------------------------------------------------

    def test_team_member_can_self_join_public_gm(self):
        self.authenticate(self.user2)
        resp = self.client.post(self.url, {}, format="json")
        self.assertEqual(resp.status_code, status.HTTP_200_OK)
        self.assertEqual(resp.data["channel"]["id"], str(self.gm.id))
        self.assertTrue(resp.data["member"])
        self.assertTrue(
            ChannelMember.objects.filter(
                channel=self.gm, user=self.user2, is_deleted=False
            ).exists()
        )

    def test_self_join_is_idempotent(self):
        self.authenticate(self.user2)
        first = self.client.post(self.url, {}, format="json")
        second = self.client.post(self.url, {}, format="json")
        self.assertEqual(first.status_code, status.HTTP_200_OK)
        self.assertEqual(second.status_code, status.HTTP_200_OK)
        # No duplicate membership row.
        self.assertEqual(
            ChannelMember.objects.filter(channel=self.gm, user=self.user2).count(),
            1,
        )

    def test_self_join_reactivates_soft_deleted_membership(self):
        # User had previously left (soft-deleted membership). Re-joining
        # flips the row back to active rather than creating a duplicate.
        ChannelMember.objects.create(
            channel=self.gm, user=self.user2, role="member", is_deleted=True
        )
        self.authenticate(self.user2)
        resp = self.client.post(self.url, {}, format="json")
        self.assertEqual(resp.status_code, status.HTTP_200_OK)
        member = ChannelMember.objects.get(channel=self.gm, user=self.user2)
        self.assertFalse(member.is_deleted)
        self.assertEqual(
            ChannelMember.objects.filter(channel=self.gm, user=self.user2).count(),
            1,
        )

    # ----- rejections --------------------------------------------------

    def test_private_gm_rejects_self_join(self):
        self.gm.is_private = True
        self.gm.save(update_fields=["is_private"])
        self.authenticate(self.user2)
        resp = self.client.post(self.url, {}, format="json")
        self.assertEqual(resp.status_code, status.HTTP_403_FORBIDDEN)
        self.assertFalse(
            ChannelMember.objects.filter(
                channel=self.gm, user=self.user2, is_deleted=False
            ).exists()
        )

    def test_non_gm_channel_rejects_self_join(self):
        mdm = Channel.objects.create(team=self.team, kind=ChannelKind.MDM, owner=self.user)
        ChannelMember.objects.create(channel=mdm, user=self.user, role="owner")
        url = reverse("v3_channel_join", args=[mdm.id])
        # A member of the chat reads the reason; a teammate who is not in it reads the same 404 a
        # missing chat gets (MIP-1502: no existence oracle).
        self.authenticate(self.user)
        self.assertEqual(
            self.client.post(url, {}, format="json").status_code, status.HTTP_400_BAD_REQUEST
        )
        self.authenticate(self.user2)
        resp = self.client.post(url, {}, format="json")
        self.assertEqual(resp.status_code, status.HTTP_404_NOT_FOUND)
        self.assertFalse(ChannelMember.objects.filter(channel=mdm, user=self.user2).exists())

    def test_non_team_member_gets_404(self):
        # An outsider (no TeamMembers row) must not be able to join — and
        # gets 404, not 403, so we don't leak the channel's existence.
        outsider = User.objects.create_user(
            username="outsider",
            email="outsider@example.com",
            password="outsiderpass123",
        )
        self.authenticate(outsider)
        resp = self.client.post(self.url, {}, format="json")
        self.assertEqual(resp.status_code, status.HTTP_404_NOT_FOUND)
        self.assertFalse(ChannelMember.objects.filter(channel=self.gm, user=outsider).exists())

    def test_unknown_channel_gets_404(self):
        url = reverse("v3_channel_join", args=[uuid.uuid4()])
        self.authenticate(self.user2)
        resp = self.client.post(url, {}, format="json")
        self.assertEqual(resp.status_code, status.HTTP_404_NOT_FOUND)
