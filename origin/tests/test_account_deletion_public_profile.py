"""The Genos Hub public profile (handle and display name) and account deletion (MIP-3714).

The account row is soft-deleted, so the CASCADE on `PublicProfile.user` never runs: deletion
removes the row itself, the clean-up command finds rows of accounts deleted earlier, and the
account export carries the profile.
"""

from io import StringIO
from unittest.mock import patch

from django.core.management import call_command
from django.test import override_settings

from origin.models.skills.skill_models import PublicProfile
from origin.services import deleted_account_leftovers
from origin.services.account_deletion import delete_account
from origin.services.account_export import build_export
from origin.services.skills import service
from origin.tests.test_account_deletion_leftovers import LeftoversFixture


class PublicProfileOnDeletionTests(LeftoversFixture):
    def setUp(self):
        super().setUp()
        PublicProfile.objects.create(user=self.leaver, handle="ana-lopez", display_name="Ana Lopez")
        PublicProfile.objects.create(user=self.mate, handle="ben-kim", display_name="Ben Kim")

    def test_deleting_the_account_removes_its_public_profile_only(self):
        delete_account(self.leaver)
        self.assertFalse(PublicProfile.objects.filter(user=self.leaver).exists())
        self.assertFalse(PublicProfile.objects.filter(display_name="Ana Lopez").exists())
        self.assertFalse(PublicProfile.objects.filter(handle="ana-lopez").exists())
        self.assertTrue(PublicProfile.objects.filter(user=self.mate, handle="ben-kim").exists())

    @override_settings(
        GENOS_SKILLS=True, GENOS_SKILLS_PUBLIC=True, GENOS_SKILLS_PUBLIC_REVIEW="off"
    )
    def test_a_copy_of_their_public_skill_stops_naming_them(self):
        with patch("origin.services.skills.hub.require_public_gate"):
            original = service.create(
                self.leaver,
                str(self.team.team_id),
                service.Fields(
                    title="Weekly update",
                    slug="weekly-update",
                    description="Write the weekly update.",
                    tags=["reports"],
                    body_markdown="# Weekly update\n\n1. Read the open tasks.",
                    visibility="public",
                ),
            )
        copy_ = service.copy(self.mate, original.pk, str(self.team.team_id))
        self.assertEqual(service.attribution(copy_, self.mate.pk)["author"]["handle"], "ana-lopez")
        delete_account(self.leaver)
        copy_.refresh_from_db()
        self.assertNotIn("ana", str(service.attribution(copy_, self.mate.pk)).lower())

    def test_the_cleanup_counts_and_removes_rows_of_accounts_deleted_earlier(self):
        type(self.leaver).objects.filter(pk=self.leaver.pk).update(is_deleted=True)
        out = StringIO()
        call_command("prune_deleted_account_leftovers", stdout=out)
        self.assertIn("public_profiles=1", out.getvalue())
        self.assertNotIn("ana", out.getvalue().lower())
        self.assertTrue(PublicProfile.objects.filter(user=self.leaver).exists())

        deleted_account_leftovers.prune(apply=True)
        self.assertFalse(PublicProfile.objects.filter(user=self.leaver).exists())
        self.assertTrue(PublicProfile.objects.filter(user=self.mate).exists())

    def test_the_account_export_carries_the_persons_own_public_profile(self):
        rows = build_export(self.leaver)["public_profile"]
        self.assertEqual(
            [(r["handle"], r["display_name"]) for r in rows], [("ana-lopez", "Ana Lopez")]
        )
        self.assertTrue(rows[0]["created_at"])
