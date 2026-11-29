"""While a skill's first public version waits for the operator, only the Hub listing waits: the
teammates and chosen people who had it keep reading and running it (MIP-2676). A flagged text, a
report and a takedown still stop everybody. The restore that ends the wait says the skill is listed.
"""

from __future__ import annotations

from django.test import override_settings

from origin.models.common.inbox_models import InboxItems
from origin.models.common.team_models import TeamMembers
from origin.models.skills.skill_models import (
    STATUS_ACTIVE,
    STATUS_IN_REVIEW,
    STATUS_REPORTED_HIDDEN,
    Skill,
)
from origin.services.skills import hub, mcp, moderation, notices, run, service
from origin.tests.test_skills_api import detail
from origin.tests.test_skills_first_review_mip2665 import FirstReviewBase
from origin.tests.test_skills_run import fields
from origin.tests.test_skills_safety import HOSTILE


class TeamKeepsItBase(FirstReviewBase):
    def team_skill_made_public(self, **over):
        """`user2`'s team skill, installed by `user`, then made public and so held."""
        over.setdefault("body_markdown", "STEP: fine")
        skill = self.skill(self.user2, "team", **over)
        self.make_public(skill)
        return skill

    def make_public(self, skill, **over):
        service.update(
            skill.owner,
            skill.id,
            service.Fields(visibility="public", accept_terms=True, **over),
        )
        skill.refresh_from_db()

    def picker(self, user):
        return run.runnable(user, self.team.team_id)


class FirstReviewHoldTests(TeamKeepsItBase):
    def test_a_teammate_keeps_reading_running_and_scheduling_it(self):
        skill = self.team_skill_made_public()
        self.assertEqual((skill.status, skill.review_audience), (STATUS_IN_REVIEW, "team"))
        self.assertEqual(service.get_readable(self.user.pk, skill.id).pk, skill.pk)
        self.assertTrue(
            Skill.objects.filter(service.visible_to(self.user.pk), pk=skill.pk).exists()
        )
        for ref in ({"name": "report"}, {"id": str(skill.id)}):
            got = self.resolve(ref)
            self.assertEqual((got.skill_id, got.author), (str(skill.id), run.AUTHOR_TEAMMATE))
        scheduled = run.resolve(
            self.user, self.team.team_id, {"id": str(skill.id)}, published_only=True
        )
        self.assertEqual(scheduled.version_no, 1)
        row = self.picker(self.user)[0]
        self.assertEqual((row["group"], row["visibility"]), (run.GROUP_TEAM, "team"))
        self.assertEqual(row["ownerName"], self.user2.username)
        self.assertEqual(
            mcp.read_skill(self.user.pk, self.team.team_id, "report")["author"], "teammate"
        )
        self.assertEqual(
            [s.pk for s in service.list_for(self.user, self.team.team_id, "team")], [skill.pk]
        )
        self.assertEqual(
            [s.pk for s in service.list_for(self.user, self.team.team_id, "installed")], [skill.pk]
        )

    def test_a_teammate_reads_it_as_the_team_skill_it_was(self):
        skill = self.team_skill_made_public()
        self.as_user(self.user)
        row = self.client.get(detail(skill.id)).json()["skill"]
        self.assertEqual((row["visibility"], row["status"]), ("team", "active"))
        self.assertEqual(row["ownerName"], self.user2.username)
        self.assertNotIn("moderationReason", row)
        self.assertNotIn("moderationKind", row)
        self.as_user(self.user2)
        row = self.client.get(detail(skill.id)).json()["skill"]
        self.assertEqual((row["visibility"], row["status"]), ("public", STATUS_IN_REVIEW))
        self.assertEqual(row["moderationKind"], "first_review")
        self.assertTrue(row["teamStillUses"])
        self.assertIn("still read and run it", self.show(skill))

    def test_a_teammate_who_had_not_installed_it_still_can(self):
        skill = self.team_skill_made_public()
        with self.assertRaises(run.InstallRequired) as caught:
            run.resolve(self.third, self.team.team_id, {"name": "report"})
        self.assertEqual(caught.exception.where, run.WHERE_TEAM)
        service.install(self.third, skill.id)
        got = run.resolve(self.third, self.team.team_id, {"name": "report"})
        self.assertEqual(got.author, run.AUTHOR_TEAMMATE)

    def test_an_older_installed_version_still_runs(self):
        skill = self.skill(self.user2, "team", body_markdown="STEP: one")
        # A draft that going public publishes as version 2; the install stays on version 1.
        self.make_public(skill, body_markdown="STEP: two")
        got = self.resolve({"id": str(skill.id)})
        self.assertEqual(got.version_no, 1)
        self.assertIn("STEP: one", got.body_markdown)

    def test_a_specific_skill_keeps_its_chosen_people_only(self):
        skill = self.skill(
            self.user2,
            "specific",
            shares=[{"kind": "user", "id": str(self.user.pk)}],
            body_markdown="STEP: fine",
        )
        service.install(self.user, skill.id)
        self.make_public(skill)
        self.assertEqual(skill.review_audience, "specific")
        self.assertEqual(self.resolve({"id": str(skill.id)}).author, run.AUTHOR_TEAMMATE)
        self.assertEqual([r["id"] for r in self.picker(self.user)], [str(skill.id)])
        with self.assertRaises(service.SkillNotFound):
            service.get_readable(self.third.pk, skill.id)
        self.assertFalse(
            Skill.objects.filter(service.visible_to(self.third.pk), pk=skill.pk).exists()
        )

    def test_the_hub_and_everybody_outside_the_team_still_wait(self):
        skill = self.team_skill_made_public()
        self.assertNotIn(skill.pk, [s.pk for s in hub.directory(self.user)[0]])
        with self.assertRaises(service.SkillNotFound):
            service.get_readable(self.outsider.pk, skill.id)
        with self.assertRaises(service.SkillNotFound):
            service.install(self.outsider, skill.id)
        self.assertFalse(
            Skill.objects.filter(service.visible_to(self.outsider.pk), pk=skill.pk).exists()
        )

    def test_a_teammate_cannot_copy_it_around_the_review(self):
        skill = self.team_skill_made_public()
        with self.assertRaises(service.SkillForbidden) as caught:
            service.copy(self.user, skill.id, self.team.team_id)
        self.assertNotIn("Thanks!", str(caught.exception))

    def test_the_public_kill_switch_does_not_take_it_from_the_team(self):
        skill = self.team_skill_made_public()
        with override_settings(GENOS_SKILLS_PUBLIC=False):
            self.assertEqual(self.resolve({"id": str(skill.id)}).skill_id, str(skill.id))

    def test_going_private_stops_the_team(self):
        skill = self.team_skill_made_public()
        service.update(self.user2, skill.id, fields(visibility="private"))
        with self.assertRaises(service.SkillNotFound):
            service.get_readable(self.user.pk, skill.id)
        self.assertEqual(self.picker(self.user), [])

    def test_a_takedown_stops_the_team(self):
        skill = self.team_skill_made_public()
        moderation.take_down(self.staff, skill.id, "No.")
        with self.assertRaises(service.SkillNotFound):
            self.resolve({"id": str(skill.id)})
        self.assertEqual(self.picker(self.user), [])

    def test_reports_still_hide_it_from_the_team(self):
        skill = self.team_skill_made_public()
        fourth = type(self.user).objects.create_user(
            username="fourth", email="fourth@example.com", password="x-pass-123"
        )
        TeamMembers.objects.create(team=self.team, attendee=fourth)
        for reporter in (self.user, self.third, fourth):
            moderation.report(reporter, skill.id, "spam", "")
        skill.refresh_from_db()
        self.assertEqual((skill.status, skill.review_audience), (STATUS_REPORTED_HIDDEN, ""))
        with self.assertRaises(service.SkillNotFound):
            service.get_readable(self.user.pk, skill.id)

    def test_its_name_stays_taken_in_the_team(self):
        self.team_skill_made_public()
        with self.assertRaises(service.SkillNameTaken):
            self.skill(self.third, "team")
        other = self.skill(self.third, "team", slug="other")
        with self.assertRaises(service.SkillNameTaken):
            service.update(self.third, other.id, service.Fields(slug="report"))

    def test_renaming_it_cannot_take_a_teammates_name(self):
        skill = self.team_skill_made_public()
        self.skill(self.third, "team", slug="other")
        with self.assertRaises(service.SkillNameTaken):
            service.update(self.user2, skill.id, service.Fields(slug="other"))

    def test_a_leaver_stops_sharing_with_their_chosen_people(self):
        skill = self.skill(
            self.user2,
            "specific",
            shares=[{"kind": "user", "id": str(self.user.pk)}],
            body_markdown="STEP: fine",
        )
        self.make_public(skill)
        service.end_sharing_for_leaver(self.user2.pk, self.team.team_id)
        with self.assertRaises(service.SkillNotFound):
            service.get_readable(self.user.pk, skill.id)

    def test_a_skill_that_was_private_is_held_for_everybody(self):
        skill = self.public(owner=self.user2)
        self.assertEqual((skill.status, skill.review_audience), (STATUS_IN_REVIEW, ""))
        with self.assertRaises(service.SkillNotFound):
            service.get_readable(self.user.pk, skill.id)
        self.as_user(self.user2)
        row = self.client.get(detail(skill.id)).json()["skill"]
        self.assertNotIn("teamStillUses", row)


class PublishAnswerTests(TeamKeepsItBase):
    def publish(self, skill, text):
        service.update(skill.owner, skill.id, fields(body_markdown=text))
        self.as_user(skill.owner)
        return self.client.post(f"{detail(skill.id)}publish/", {}, format="json")

    def test_the_answer_says_when_the_new_version_is_held(self):
        skill = self.team_skill_made_public()
        moderation.restore(self.staff, skill.id)
        clean = self.publish(skill, "STEP: better")
        self.assertEqual((clean.status_code, clean.json()["status"]), (201, STATUS_ACTIVE))
        flagged = self.publish(skill, HOSTILE)
        self.assertEqual((flagged.status_code, flagged.json()["status"]), (201, STATUS_IN_REVIEW))


class ScanHoldTests(TeamKeepsItBase):
    def test_a_flagged_team_skill_going_public_stops_the_team_too(self):
        skill = self.team_skill_made_public(body_markdown=HOSTILE)
        self.assertEqual((skill.status, skill.review_audience), (STATUS_IN_REVIEW, ""))
        self.assertFalse(service.is_first_review_hold(skill))
        with self.assertRaises(service.SkillNotFound):
            service.get_readable(self.user.pk, skill.id)
        with self.assertRaises(service.SkillNotFound):
            self.resolve({"id": str(skill.id)})
        with self.assertRaises(service.SkillNotFound):
            run.resolve(self.user2, self.team.team_id, {"id": str(skill.id)}, published_only=True)
        self.assertEqual(self.picker(self.user), [])
        self.assertEqual(list(service.list_for(self.user, self.team.team_id, "team")), [])


class ListedNoticeTests(TeamKeepsItBase):
    def notice(self, skill):
        item = InboxItems.objects.filter(
            receiver=skill.owner, item_optionals__event=notices.RESTORED
        ).get()
        return [block["content"][0]["text"] for block in item.item_body]

    def restore(self, skill, reason=""):
        with self.captureOnCommitCallbacks(execute=True):
            moderation.restore(self.staff, skill.id, reason)

    def test_the_restore_after_a_first_review_says_it_is_listed(self):
        skill = self.team_skill_made_public()
        self.restore(skill)
        self.assertEqual(self.notice(skill), ["Your skill /report is now listed in Genos Hub"])
        skill.refresh_from_db()
        self.assertEqual((skill.status, skill.review_audience), (STATUS_ACTIVE, ""))

    def test_in_japanese(self):
        self.user2.language = "ja"
        self.user2.save(update_fields=["language"])
        skill = self.team_skill_made_public()
        self.restore(skill)
        self.assertEqual(self.notice(skill), ["スキル /report が Genos Hub に掲載されました"])

    def test_after_a_flag_it_is_back(self):
        skill = self.team_skill_made_public(body_markdown=HOSTILE)
        self.restore(skill)
        self.assertEqual(self.notice(skill)[0], "Your skill /report is back")

    def test_a_skill_made_private_while_waiting_is_not_said_to_be_listed(self):
        skill = self.team_skill_made_public()
        service.update(self.user2, skill.id, fields(visibility="private"))
        self.restore(skill)
        self.assertEqual(self.notice(skill)[0], "Your skill /report is back")
