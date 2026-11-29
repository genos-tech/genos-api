"""Public skills are judged by today's scan, not the one of the day they were published (MIP-2647):
`skills_moderate --rescan` (dry run first) and the hold on the way to public."""

from __future__ import annotations

from io import StringIO

from django.core.management import CommandError, call_command

from origin.models.common.ops_models import OpsAlert
from origin.models.skills.skill_models import (
    STATUS_ACTIVE,
    STATUS_IN_REVIEW,
    STATUS_TAKEN_DOWN,
    Skill,
    SkillVersion,
)
from origin.services.skills import guard, moderation, service
from origin.tests.test_skills_run import fields
from origin.tests.test_skills_safety import HOSTILE, SafetyBase

# What an older scan stored for a text it let through.
CLEAN = {"held": False, "codes": [], "findings": []}


class RescanBase(SafetyBase):
    def listed_before_the_patterns(self, **over):
        """A public, active skill whose text today's scan flags but whose stored result passed."""
        skill = self.public_skill(body_markdown="STEP: fine", **over)
        SkillVersion.objects.filter(skill=skill).update(body_markdown=HOSTILE, scan_result=CLEAN)
        return skill

    def rescan(self, *args):
        out = StringIO()
        call_command("skills_moderate", "--rescan", *args, stdout=out)
        return out.getvalue()

    def status(self, skill):
        return Skill.objects.get(pk=skill.pk).status

    def stored(self, skill):
        return SkillVersion.objects.get(skill=skill).scan_result


class RescanCommandTests(RescanBase):
    def test_the_dry_run_counts_and_changes_nothing(self):
        flagged = self.listed_before_the_patterns(slug="flagged", title="Secret title")
        clean = self.public_skill(slug="clean", body_markdown="STEP: fine")
        out = self.rescan()
        self.assertIn("Public skills scanned: 2", out)
        self.assertIn("Would be held: 1", out)
        self.assertIn(str(flagged.pk), out)
        self.assertNotIn(str(clean.pk), out)
        # Counts and ids only: no name, text or account travels.
        for private in ("flagged", "Secret title", "evil.example", self.outsider.username):
            self.assertNotIn(private, out)
        self.assertEqual(self.status(flagged), STATUS_ACTIVE)
        self.assertEqual(self.stored(flagged), CLEAN)
        self.assertFalse(OpsAlert.objects.filter(key=f"skill:{flagged.pk}").exists())

    def test_apply_holds_as_a_publish_does(self):
        flagged = self.listed_before_the_patterns(slug="flagged")
        clean = self.public_skill(slug="clean", body_markdown="STEP: fine")
        out = self.rescan("--apply")
        self.assertIn("Held: 1", out)
        flagged.refresh_from_db()
        self.assertEqual(flagged.status, STATUS_IN_REVIEW)
        self.assertIsNone(flagged.moderated_by_id)
        self.assertIn("automatic check", flagged.moderation_reason)
        self.assertEqual(self.status(clean), STATUS_ACTIVE)
        self.assertTrue(self.stored(flagged)["held"])
        self.assertTrue(OpsAlert.objects.filter(key=f"skill:{flagged.pk}").exists())
        with self.assertRaises(service.SkillNotFound):
            service.get_readable(self.user.pk, flagged.pk)
        # A second run finds nothing: the held one is no longer active.
        self.assertIn("Held: 0", self.rescan("--apply"))

    def test_a_restored_version_is_not_held_again_but_the_next_one_is_judged(self):
        skill = self.listed_before_the_patterns()
        self.rescan("--apply")
        moderation.restore(self.staff, skill.id)
        self.assertIn("Would be held: 0", self.rescan())
        self.assertIn("Held: 0", self.rescan("--apply"))
        self.assertEqual(self.status(skill), STATUS_ACTIVE)
        service.update(self.outsider, skill.id, fields(body_markdown=HOSTILE + " again"))
        service.publish(self.outsider, skill.id)
        self.assertEqual(self.status(skill), STATUS_IN_REVIEW)

    def test_official_team_and_taken_down_skills_are_left_alone(self):
        official = self.listed_before_the_patterns(slug="ours")
        Skill.objects.filter(pk=official.pk).update(is_official=True)
        team = self.skill(self.user2, "team", slug="team-one", body_markdown=HOSTILE)
        down = self.listed_before_the_patterns(slug="gone")
        moderation.take_down(self.staff, down.id, "Spam.")
        out = self.rescan("--apply")
        self.assertIn("Public skills scanned: 0", out)
        self.assertEqual(self.status(official), STATUS_ACTIVE)
        self.assertEqual(self.status(team), STATUS_ACTIVE)
        self.assertEqual(self.status(down), STATUS_TAKEN_DOWN)

    def test_rescan_goes_alone(self):
        with self.assertRaises(CommandError):
            self.rescan("--takedown", "x")


class RescanPinnedVersionTests(RescanBase):
    """MIP-2654: an older version still runs for the install pinned to it."""

    def pinned_then_published(self, *, pin=True, **over):
        """Version 1 (flagged by today's patterns, passed then) pinned by user2; clean version 2."""
        skill = self.public_skill(body_markdown="STEP: fine", install=False, **over)
        if pin:
            service.install(self.user2, skill.id)
        service.update(self.outsider, skill.id, fields(body_markdown="STEP: still fine"))
        service.publish(self.outsider, skill.id)
        SkillVersion.objects.filter(skill=skill, version_no=1).update(
            body_markdown=HOSTILE, scan_result=CLEAN
        )
        return Skill.objects.get(pk=skill.pk)

    def test_the_pinned_flagged_version_is_named_and_not_held(self):
        skill = self.pinned_then_published(slug="pinned-one", title="Secret title")
        for args in ((), ("--apply",)):
            out = self.rescan(*args)
            self.assertIn("Older pinned versions to read: 1", out)
            self.assertIn(f"{skill.pk} version 1\n", out)
            self.assertIn("Held: 0" if args else "Would be held: 0", out)
            for private in ("pinned-one", "Secret title", "evil.example", self.user2.username):
                self.assertNotIn(private, out)
        self.assertEqual(self.status(skill), STATUS_ACTIVE)
        self.assertEqual(SkillVersion.objects.get(skill=skill, version_no=1).scan_result, CLEAN)

    def test_an_older_version_nobody_is_pinned_to_is_not_named(self):
        self.pinned_then_published(pin=False)
        self.assertIn("Older pinned versions to read: 0", self.rescan())

    def test_a_version_before_the_public_one_cannot_run_and_is_not_named(self):
        skill = self.pinned_then_published()
        Skill.objects.filter(pk=skill.pk).update(public_from_version_no=2)
        self.assertIn("Older pinned versions to read: 0", self.rescan())

    def test_it_is_still_named_when_the_newest_version_is_held(self):
        skill = self.pinned_then_published()
        SkillVersion.objects.filter(skill=skill, version_no=2).update(body_markdown=HOSTILE)
        out = self.rescan("--apply")
        self.assertIn("Held: 1", out)
        self.assertIn(f"{skill.pk} version 1\n", out)

    def test_a_version_an_operator_restored_is_not_named_again(self):
        skill = self.listed_before_the_patterns()  # installed by self.user
        self.rescan("--apply")  # holds version 1 and records why on it
        moderation.restore(self.staff, skill.id)
        service.update(self.outsider, skill.id, fields(body_markdown="STEP: fixed"))
        service.publish(self.outsider, skill.id)
        self.assertEqual(self.status(skill), STATUS_ACTIVE)
        self.assertIn("Older pinned versions to read: 0", self.rescan())


class ShowVersionTests(RescanBase):
    """MIP-2664: `--show <id> --version-no <n>` reads the older version the rescan names."""

    pinned_then_published = RescanPinnedVersionTests.pinned_then_published

    def show(self, skill, *args):
        out = StringIO()
        call_command("skills_moderate", "--show", str(skill.pk), *args, stdout=out)
        return out.getvalue()

    def test_it_prints_the_older_text_and_what_todays_scan_says(self):
        skill = self.pinned_then_published(title="Old title")
        out = self.show(skill, "--version-no", "1")
        self.assertIn("--- the text of version 1 ---\n" + HOSTILE, out)
        self.assertNotIn("still fine", out)
        self.assertIn("Scan stored: {'held': False", out)
        self.assertIn("Scan now: {'held': True", out)
        self.assertIn("installs pinned to it: 1", out)
        self.assertIn("Title: Old title", out)
        # Reads only, and no account is named.
        self.assertEqual(SkillVersion.objects.get(skill=skill, version_no=1).scan_result, CLEAN)
        self.assertEqual(self.status(skill), STATUS_ACTIVE)
        for person in (self.user2, self.outsider):
            self.assertNotIn(person.username, out)
            self.assertNotIn(person.email, out)

    def test_without_it_show_prints_the_published_text_as_before(self):
        out = self.show(self.pinned_then_published())
        self.assertIn("STEP: still fine", out)
        self.assertNotIn("evil.example", out)

    def test_an_unknown_number_is_a_clear_error(self):
        skill = self.pinned_then_published()
        for number in ("7", "0"):
            with self.assertRaisesMessage(
                CommandError, f"No version {number} of this skill. Versions: 1, 2."
            ):
                self.show(skill, "--version-no", number)

    def test_team_only_history_of_a_public_skill_is_not_printed(self):
        skill = self.pinned_then_published()
        Skill.objects.filter(pk=skill.pk).update(public_from_version_no=2)
        with self.assertRaisesMessage(CommandError, "before the skill became public"):
            self.show(skill, "--version-no", "1")

    def test_it_goes_with_show_only(self):
        skill = self.pinned_then_published()
        for args in ((), ("--rescan",), ("--takedown", str(skill.pk))):
            with self.assertRaisesMessage(CommandError, "--version-no goes with --show only."):
                call_command("skills_moderate", *args, "--version-no", "1", stdout=StringIO())


class HoldOnTheWayToPublicTests(RescanBase):
    def test_a_version_an_older_scan_passed_is_scanned_again(self):
        skill = self.skill(self.user, "team", body_markdown="STEP: fine")
        SkillVersion.objects.filter(skill=skill).update(body_markdown=HOSTILE, scan_result=CLEAN)
        skill = Skill.objects.get(pk=skill.pk)
        skill.visibility = "public"
        skill.save(update_fields=["visibility"])
        self.assertTrue(service.hold_if_flagged(skill))
        self.assertEqual(self.status(skill), STATUS_IN_REVIEW)
        self.assertTrue(self.stored(skill)["held"])

    def test_a_restored_version_stays_out_when_it_goes_public_again(self):
        skill = self.skill(self.outsider, "public", body_markdown=HOSTILE)
        self.assertEqual(self.status(skill), STATUS_IN_REVIEW)
        moderation.restore(self.staff, skill.id)
        skill = Skill.objects.get(pk=skill.pk)
        self.assertTrue(guard.scan(HOSTILE).held)
        self.assertFalse(service.hold_if_flagged(skill))
        self.assertEqual(self.status(skill), STATUS_ACTIVE)
