"""Tests for per-tier per-file upload size limits.

`check_upload_size` resolution ladder: tier `upload_max_mb` →
endpoint fallback (chat surfaces keep their historical flat 25 MiB)
→ `ABSOLUTE_MAX_UPLOAD_BYTES` ceiling. Wired into all 7 attachment
endpoints; integration-tested here on the task-body and personal-note
attachment endpoints (the others share the exact same two-line guard).
"""

from types import SimpleNamespace

from django.conf import settings
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import override_settings

from origin.models.note.common_note_models import NotePermissionMaster
from origin.models.note.personal_note_models import PersonalNoteMaster
from origin.models.project.prj_models import ProjectMaster, ProjectMembers
from origin.models.task.task_models import TaskMaster
from origin.search_engine import quota
from origin.views.utils.note_role import ROLE_OWNER
from origin.views.utils.upload_limits import (
    ABSOLUTE_MAX_UPLOAD_BYTES,
    EDGE_REQUEST_LIMIT_BYTES,
    check_upload_size,
)

from .test_base import BaseAPITestCase
from .test_quota_monthly import TEST_QUOTAS, _search_engine_with_quotas
from .test_upload_validation import PNG_BYTES

MIB = 1024 * 1024

# Same shape as TEST_QUOTAS but with a tiny free-tier file cap so
# integration tests can use ~1 MiB payloads.
UPLOAD_QUOTAS = {
    tier: {**cfg, "upload_max_mb": (1 if tier == "free" else cfg["upload_max_mb"])}
    for tier, cfg in TEST_QUOTAS.items()
}


def _stub_file(size):
    return SimpleNamespace(size=size)


class UploadTestBase(BaseAPITestCase):
    def setUp(self):
        super().setUp()
        self.authenticate()
        quota.invalidate_effective_tier([self.user.id, self.user2.id])

    def tearDown(self):
        quota.invalidate_effective_tier([self.user.id, self.user2.id])
        super().tearDown()


@override_settings(SEARCH_ENGINE=_search_engine_with_quotas(UPLOAD_QUOTAS))
class CheckUploadSizeHelperTests(UploadTestBase):
    def test_tier_limit_applies(self):
        res = check_upload_size(self.user, _stub_file(2 * MIB))
        self.assertIsNotNone(res)
        self.assertEqual(res.status_code, 413)
        self.assertTrue(res.data["limit_reached"])
        self.assertEqual(res.data["category"], "upload_size")
        self.assertEqual(res.data["limit_mb"], 1)

    def test_under_tier_limit_passes(self):
        self.assertIsNone(check_upload_size(self.user, _stub_file(MIB // 2)))

    def test_paid_tier_gets_bigger_limit(self):
        self.user.tier = "pro"  # 25 MB in UPLOAD_QUOTAS
        self.user.save(update_fields=["tier"])
        quota.invalidate_effective_tier([self.user.id])
        self.assertIsNone(check_upload_size(self.user, _stub_file(2 * MIB)))
        self.assertIsNotNone(check_upload_size(self.user, _stub_file(26 * MIB)))

    def test_team_plan_lifts_file_limit(self):
        self.team.plan = "pro"
        self.team.save(update_fields=["plan"])
        quota.invalidate_effective_tier([self.user.id])
        self.assertIsNone(check_upload_size(self.user, _stub_file(2 * MIB)))


class FallbackBehaviorTests(UploadTestBase):
    """With the SHIPPED config the free tier's 5 MB cap
    beats the chat endpoints' historical 25 MiB fallback; the fallback
    and the absolute ceiling only apply to tiers WITHOUT a file cap
    (exercised via TEST_QUOTAS' unlimited enterprise tier)."""

    def test_shipped_free_cap_beats_chat_fallback(self):
        res = check_upload_size(self.user, _stub_file(6 * MIB), fallback_bytes=25 * MIB)
        self.assertIsNotNone(res)
        self.assertEqual(res.data["limit_mb"], 5)
        self.assertIsNone(
            check_upload_size(self.user, _stub_file(4 * MIB), fallback_bytes=25 * MIB)
        )

    @override_settings(SEARCH_ENGINE=_search_engine_with_quotas(TEST_QUOTAS))
    def test_fallback_applies_when_tier_has_no_cap(self):
        self.user.tier = "enterprise"  # upload_max_mb None in TEST_QUOTAS
        self.user.save(update_fields=["tier"])
        quota.invalidate_effective_tier([self.user.id])
        fallback = 25 * MIB
        self.assertIsNone(
            check_upload_size(self.user, _stub_file(24 * MIB), fallback_bytes=fallback)
        )
        res = check_upload_size(self.user, _stub_file(26 * MIB), fallback_bytes=fallback)
        self.assertIsNotNone(res)
        self.assertEqual(res.data["limit_mb"], 25)

    @override_settings(SEARCH_ENGINE=_search_engine_with_quotas(TEST_QUOTAS))
    def test_ceiling_when_no_tier_cap_and_no_fallback(self):
        self.user.tier = "enterprise"
        self.user.save(update_fields=["tier"])
        quota.invalidate_effective_tier([self.user.id])
        self.assertIsNone(check_upload_size(self.user, _stub_file(ABSOLUTE_MAX_UPLOAD_BYTES)))
        res = check_upload_size(self.user, _stub_file(ABSOLUTE_MAX_UPLOAD_BYTES + 1))
        self.assertIsNotNone(res)
        self.assertEqual(res.status_code, 413)


class EdgeLimitTests(UploadTestBase):
    """Nothing the app accepts or advertises may be larger than what the edge
    in front of it lets through."""

    # Room for the multipart boundaries, part headers and the other form fields.
    MULTIPART_ALLOWANCE = 256 * 1024

    def test_the_ceiling_fits_under_the_edge_limit(self):
        self.assertLess(
            ABSOLUTE_MAX_UPLOAD_BYTES + self.MULTIPART_ALLOWANCE, EDGE_REQUEST_LIMIT_BYTES
        )

    def test_no_shipped_tier_promises_more_than_the_ceiling(self):
        for tier, cfg in settings.SEARCH_ENGINE["TIER_QUOTAS"].items():
            with self.subTest(tier=tier):
                self.assertIsNotNone(cfg["upload_max_mb"])
                self.assertLessEqual(cfg["upload_max_mb"] * MIB, ABSOLUTE_MAX_UPLOAD_BYTES)

    @override_settings(
        SEARCH_ENGINE=_search_engine_with_quotas(
            {tier: {**cfg, "upload_max_mb": 500} for tier, cfg in TEST_QUOTAS.items()}
        )
    )
    def test_a_larger_tier_value_is_capped(self):
        self.assertIsNone(check_upload_size(self.user, _stub_file(ABSOLUTE_MAX_UPLOAD_BYTES)))
        res = check_upload_size(self.user, _stub_file(ABSOLUTE_MAX_UPLOAD_BYTES + 1))
        self.assertIsNotNone(res)
        self.assertEqual(res.data["limit_mb"], 95)


@override_settings(SEARCH_ENGINE=_search_engine_with_quotas(UPLOAD_QUOTAS))
class UploadEndpointIntegrationTests(UploadTestBase):
    def _big_file(self, field_name):
        return SimpleUploadedFile(field_name, b"x" * (2 * MIB), content_type="image/png")

    def _small_file(self, field_name):
        return SimpleUploadedFile(field_name, b"x" * 1024, content_type="image/png")

    def test_task_body_attachment_413_over_tier_limit(self):
        project = ProjectMaster.objects.create(
            team=self.team,
            project_name="Upload Project",
            owner=self.user,
            project_system_user=self.user,
        )
        ProjectMembers.objects.create(team=self.team, project=project, attendee=self.user)
        task = TaskMaster.objects.create(
            team=self.team, project=project, reporter=self.user, title="t", status="Open"
        )
        res = self.client.post(
            "/api/v2/task/body/attachment/",
            {
                "task_id": task.task_id,
                "uploader": str(self.user.id),
                "body_attachment_file": self._big_file("big.png"),
            },
            format="multipart",
        )
        self.assertEqual(res.status_code, 413)
        self.assertEqual(res.data["category"], "upload_size")

    def test_personal_note_attachment_413_over_tier_limit_and_ok_under(self):
        note = PersonalNoteMaster.objects.create(
            team=self.team, owner=self.user, title="n", body=[]
        )
        NotePermissionMaster.objects.create(
            team=self.team,
            user=self.user,
            note_id=note.note_id,
            note_type=1,
            role_id=ROLE_OWNER,
        )
        res = self.client.post(
            "/api/v2/note/personal/attachment/",
            {
                "note_id": note.note_id,
                "uploader": str(self.user.id),
                "note_attachment_file": self._big_file("big.png"),
            },
            format="multipart",
        )
        self.assertEqual(res.status_code, 413)

        res = self.client.post(
            "/api/v2/note/personal/attachment/",
            {
                "note_id": note.note_id,
                "uploader": str(self.user.id),
                "note_attachment_file": self._small_file("small.png"),
            },
            format="multipart",
        )
        self.assertEqual(res.status_code, 200)


@override_settings(SEARCH_ENGINE=_search_engine_with_quotas(UPLOAD_QUOTAS))
class AvatarUploadSizeTests(UploadTestBase):
    """Avatars are subject to the same per-tier ceiling as everything else.

    They were the one upload family with NO size check at all — not
    tier-aware, not even a flat cap. The asymmetry was the tell: a free
    user 413'd on a 2 MiB chat attachment could store an arbitrarily
    large file as their avatar, on the same media volume, and every
    surface renders it inline.

    All four are asserted rather than one representative, because they
    are four separate views in four modules that happen to share a
    contract — exactly the shape where a fix lands on three of them.
    """

    def _big(self, name="big.png"):
        # 2 MiB against the 1 MiB free cap in UPLOAD_QUOTAS.
        return SimpleUploadedFile(name, b"x" * (2 * MIB), content_type="image/png")

    def _assert_rejected(self, res):
        self.assertEqual(res.status_code, 413)
        self.assertEqual(res.data["category"], "upload_size")
        self.assertTrue(res.data["limit_reached"])

    def test_user_avatar_over_tier_limit_is_rejected(self):
        self._assert_rejected(
            self.client.put(
                "/api/v2/user/profile/image/",
                {"user_profile_image": self._big()},
                format="multipart",
            )
        )

    def test_team_avatar_over_tier_limit_is_rejected(self):
        self._assert_rejected(
            self.client.put(
                "/api/v2/team/profile/image/",
                {"team_id": str(self.team.team_id), "team_profile_image": self._big()},
                format="multipart",
            )
        )

    def test_project_avatar_over_tier_limit_is_rejected(self):
        project = ProjectMaster.objects.create(
            team=self.team,
            project_name="Avatar Project",
            owner=self.user,
            project_system_user=self.user,
        )
        ProjectMembers.objects.create(team=self.team, project=project, attendee=self.user)
        self._assert_rejected(
            self.client.put(
                "/api/v2/project/profile/image/",
                {"project_id": str(project.project_id), "profile_image": self._big()},
                format="multipart",
            )
        )

    def test_channel_avatar_over_tier_limit_is_rejected(self):
        from origin.models.chat.unified_models import Channel, ChannelKind, ChannelMember

        channel = Channel.objects.create(
            team=self.team,
            kind=ChannelKind.GM,
            title="Avatar GM",
            owner=self.user,
        )
        ChannelMember.objects.create(channel=channel, user=self.user, role="owner")
        self._assert_rejected(
            self.client.put(
                f"/api/v3/channels/{channel.id}/profile/image/",
                {"profile_image": self._big()},
                format="multipart",
            )
        )

    def test_an_avatar_under_the_limit_still_uploads(self):
        """The guard must not have closed the endpoint outright. Real PNG
        bytes, since avatars are content-sniffed too (MIP-726)."""
        res = self.client.put(
            "/api/v2/user/profile/image/",
            {"user_profile_image": SimpleUploadedFile("ok.png", PNG_BYTES, "image/png")},
            format="multipart",
        )
        self.assertEqual(res.status_code, 200)
