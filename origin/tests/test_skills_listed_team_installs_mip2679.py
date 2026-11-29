"""Listing a team skill in Genos Hub changes nothing for the teammates who had it (MIP-2679): they
keep the version they installed, older than the public ones included, and its author stays a
teammate. Everybody else gets the public rules, and a flagged text still stops everybody.
"""

from __future__ import annotations

from django.test import override_settings

from origin.models.common.team_models import TeamMembers
from origin.models.skills.skill_models import STATUS_IN_REVIEW, Skill
from origin.services.skills import mcp, moderation, run, service
from origin.tests.test_skills_review_team_mip2676 import TeamKeepsItBase
from origin.tests.test_skills_run import fields
from origin.tests.test_skills_safety import HOSTILE


class ListedBase(TeamKeepsItBase):
    auto_confirm = False  # the confirmation of an outside author is what is tested

    def old_team_skill(self, **over):
        """`user2`'s team skill, installed by `user` on version 1."""
        return self.skill(self.user2, "team", body_markdown="STEP: one", **over)

    def list_it(self, skill, text="STEP: two"):
        """Make it public with a changed draft (version 2), then let the operator list it."""
        self.make_public(skill, body_markdown=text)
        moderation.restore(self.staff, skill.id)
        skill.refresh_from_db()

    def scheduled(self, skill, user=None):
        """What a schedule resolves."""
        return run.resolve(
            user or self.user, self.team.team_id, {"id": str(skill.id)}, published_only=True
        )

    def versions(self, skill, user):
        return sorted(v.version_no for v in service.versions_of(user.pk, skill.id)[1])


class TeammateAfterListingTests(ListedBase):
    def test_before_and_after_listing_the_older_install_runs_the_same(self):
        skill = self.old_team_skill()
        before = self.scheduled(skill)
        self.make_public(skill, body_markdown="STEP: two")
        waiting = self.scheduled(skill)
        moderation.restore(self.staff, skill.id)
        for got in (waiting, self.scheduled(skill), self.resolve({"name": "report"})):
            self.assertEqual(
                (got.version_no, got.author, got.body_markdown),
                (1, run.AUTHOR_TEAMMATE, before.body_markdown),
            )
        self.assertEqual(self.versions(skill, self.user), [1, 2])

    def test_no_confirmation_and_no_outside_author_anywhere(self):
        skill = self.old_team_skill()
        self.list_it(skill)
        self.assertTrue(run.run_card(self.user, self.team.team_id, skill.id)["confirmed"])
        self.assertFalse(service.update_diff(self.user, skill.id)["needsConfirmation"])
        read = mcp.read_skill(self.user.pk, self.team.team_id, "report")
        self.assertEqual((read["author"], read["version_no"]), ("teammate", 1))
        listed = mcp.list_runnable(self.user.pk, self.team.team_id)["skills"]
        self.assertEqual([r["author"] for r in listed if r["slug"] == "report"], ["teammate"])
        copied = service.copy(self.user, skill.id, self.team.team_id)
        self.assertIsNone(copied.outside_source_at)

    def test_an_update_after_listing_is_still_a_teammates(self):
        skill = self.old_team_skill()
        self.list_it(skill)
        service.accept_update(self.user, skill.id)
        got = self.scheduled(skill)
        self.assertEqual((got.version_no, got.author), (2, run.AUTHOR_TEAMMATE))

    @override_settings(GENOS_SKILLS_PUBLIC_REVIEW="off")
    def test_listed_without_a_review(self):
        skill = self.old_team_skill()
        self.make_public(skill, body_markdown="STEP: two")
        got = self.scheduled(skill)
        self.assertEqual((got.version_no, got.author), (1, run.AUTHOR_TEAMMATE))

    def test_installed_while_it_waited(self):
        skill = self.old_team_skill()
        self.make_public(skill, body_markdown="STEP: two")
        service.install(self.third, skill.id)
        moderation.restore(self.staff, skill.id)
        self.assertEqual(self.scheduled(skill, self.third).author, run.AUTHOR_TEAMMATE)

    def test_reports_that_interrupt_the_wait_do_not_forget_it(self):
        skill = self.old_team_skill()
        self.make_public(skill, body_markdown="STEP: two")
        service.install(self.third, skill.id)
        moderation.take_down(self.staff, skill.id, "Checking.")
        moderation.restore(self.staff, skill.id)
        self.assertEqual(self.scheduled(skill, self.third).author, run.AUTHOR_TEAMMATE)

    def test_held_before_this_was_recorded(self):
        skill = self.old_team_skill()
        self.make_public(skill, body_markdown="STEP: two")
        skill.installs.update(from_team=False)
        moderation.restore(self.staff, skill.id)
        self.assertEqual(self.scheduled(skill).version_no, 1)


class EverybodyElseTests(ListedBase):
    def test_an_outside_reader_gets_the_public_rules(self):
        skill = self.old_team_skill()
        self.list_it(skill)
        service.install(self.outsider, skill.id)
        self.assertEqual(self.versions(skill, self.outsider), [2])
        with self.assertRaises(service.SkillNeedsConfirmation) as caught:
            run.resolve(self.outsider, self.other_team.team_id, {"id": str(skill.id)})
        self.assertTrue(caught.exception.extra["outside"])
        self.assertFalse(service.kept_from_team(skill, self.outsider.pk))
        copied = service.copy(self.outsider, skill.id, self.other_team.team_id)
        self.assertIsNotNone(copied.outside_source_at)

    def test_a_teammate_installing_from_the_hub_afterwards_gets_the_public_rules(self):
        skill = self.old_team_skill()
        self.list_it(skill)
        service.install(self.third, skill.id)
        self.assertEqual(self.versions(skill, self.third), [2])
        with self.assertRaises(service.SkillNeedsConfirmation):
            self.scheduled(skill, self.third)

    def test_in_another_team_it_is_a_public_skill(self):
        skill = self.old_team_skill()
        self.list_it(skill)
        TeamMembers.objects.create(team=self.other_team, attendee=self.user)
        other = self.other_team.team_id
        with self.assertRaises(service.SkillNeedsConfirmation) as caught:
            run.resolve(self.user, other, {"id": str(skill.id)})
        self.assertTrue(caught.exception.extra["outside"])
        listed = mcp.list_runnable(self.user.pk, other)["skills"]
        self.assertEqual([r["author"] for r in listed if r["slug"] == "report"], ["outside"])
        self.assertIsNotNone(service.copy(self.user, skill.id, other).outside_source_at)

    def test_a_teammate_who_left_the_team(self):
        skill = self.old_team_skill()
        service.install(self.third, skill.id)  # `self.user` owns the team and cannot leave it
        self.list_it(skill)
        self.assertTrue(service.kept_from_team(skill, self.third.pk))
        TeamMembers.objects.filter(team=self.team, attendee=self.third).update(is_deleted=True)
        self.assertFalse(service.kept_from_team(skill, self.third.pk))
        self.assertEqual(self.versions(skill, self.third), [2])

    def test_an_author_who_left_the_team_is_no_longer_a_teammate(self):
        skill = self.old_team_skill()
        self.list_it(skill)
        TeamMembers.objects.filter(team=self.team, attendee=self.user2).update(is_deleted=True)
        self.assertFalse(service.kept_from_team(skill, self.user.pk))

    def test_going_private_forgets_it(self):
        skill = self.old_team_skill()
        self.list_it(skill)
        service.update(self.user2, skill.id, fields(visibility="private"))
        self.make_public(skill)
        self.assertFalse(skill.installs.filter(from_team=True).exists())

    def test_only_the_chosen_people_of_a_specific_skill(self):
        skill = self.skill(
            self.user2,
            "specific",
            shares=[{"kind": "user", "id": str(self.user.pk)}],
            body_markdown="STEP: one",
        )
        service.install(self.user, skill.id)
        # A teammate it is not shared with, holding an install from before.
        skill.installs.create(user=self.third, version_no=1)
        self.list_it(skill)
        self.assertEqual(
            list(skill.installs.filter(from_team=True).values_list("user_id", flat=True)),
            [self.user.pk],
        )


class ScanHoldUnchangedTests(ListedBase):
    def test_a_flagged_version_after_listing_still_stops_the_teammate(self):
        skill = self.old_team_skill()
        self.list_it(skill)
        service.update(self.user2, skill.id, fields(body_markdown=HOSTILE))
        service.publish(self.user2, skill.id)
        self.assertEqual(Skill.objects.get(pk=skill.pk).status, STATUS_IN_REVIEW)
        with self.assertRaises(service.SkillNotFound):
            self.scheduled(skill)

    def test_a_flagged_text_going_public_stops_the_teammate_until_restored(self):
        skill = self.old_team_skill()
        self.make_public(skill, body_markdown=HOSTILE)
        with self.assertRaises(service.SkillNotFound):
            self.scheduled(skill)
        moderation.restore(self.staff, skill.id)
        self.assertEqual(self.scheduled(skill).version_no, 1)
