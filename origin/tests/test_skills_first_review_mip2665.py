"""Each skill's first public version of a non-official author waits for the operator (MIP-2665):
held even with a clean scan, with its own sentence to the author, and only that once."""

from __future__ import annotations

from io import StringIO

from django.conf import settings
from django.core.management import call_command
from django.test import SimpleTestCase, override_settings

from origin.models.common.inbox_models import InboxItems
from origin.models.common.ops_models import OpsAlert
from origin.models.skills.skill_models import (
    STATUS_ACTIVE,
    STATUS_IN_REVIEW,
    STATUS_REPORTED_HIDDEN,
    Skill,
)
from origin.services.skills import moderation, notices, service
from origin.tests.test_skills_api import detail
from origin.tests.test_skills_run import fields
from origin.tests.test_skills_safety import HOSTILE, SafetyBase

APPROVED = (
    "Thanks! New public skills get a short review before they're listed in Genos Hub. "
    "We'll list it once it's checked; nothing for you to do."
)


class DefaultRuleTests(SimpleTestCase):
    def test_the_rule_is_on_unless_the_server_says_otherwise(self):
        self.assertEqual(settings.GENOS_SKILLS_PUBLIC_REVIEW, "first_public_version")
        self.assertEqual(service.FIRST_REVIEW_REASON, APPROVED)


@override_settings(GENOS_SKILLS_PUBLIC_REVIEW="first_public_version")
class FirstReviewBase(SafetyBase):
    def public(self, owner=None, **over):
        """A skill made public through the service, with a clean text."""
        over.setdefault("body_markdown", "STEP: fine")
        skill = self.skill(owner or self.outsider, "public", install=False, **over)
        skill.refresh_from_db()
        return skill

    def status(self, skill):
        return Skill.objects.get(pk=skill.pk).status

    def show(self, skill):
        out = StringIO()
        call_command("skills_moderate", "--show", str(skill.pk), stdout=out)
        return out.getvalue()


class FirstPublicVersionTests(FirstReviewBase):
    def test_a_clean_first_public_version_is_held_and_nobody_else_reads_it(self):
        skill = self.public()
        self.assertEqual(skill.status, STATUS_IN_REVIEW)
        self.assertEqual(skill.moderation_reason, APPROVED)
        self.assertIsNone(skill.moderated_by_id)
        self.assertFalse(skill.versions.get().scan_result["held"])
        self.assertEqual(service.get_readable(self.outsider.pk, skill.id).pk, skill.pk)
        with self.assertRaises(service.SkillNotFound):
            service.get_readable(self.user.pk, skill.id)
        with self.assertRaises(service.SkillNotFound):
            service.install(self.user, skill.id)

    def test_the_operator_alert_names_the_review_and_not_a_flag(self):
        skill = self.public()
        alert = OpsAlert.objects.get(key=f"skill:{skill.pk}")
        self.assertEqual(
            alert.summary,
            f"Skill held for review: /{skill.slug} ({skill.pk}), first public version review",
        )
        self.assertEqual(alert.detail["hold_reason"], "first public version review")
        self.assertNotIn("flagged", alert.summary + str(alert.detail))
        self.assertIn("Held for: first public version review", self.show(skill))

    def test_the_author_gets_the_approved_sentence_in_their_language(self):
        with self.captureOnCommitCallbacks(execute=True):
            skill = self.public()
        item = InboxItems.objects.get(receiver=self.outsider, item_optionals__kind=notices.KIND)
        self.assertEqual(item.item_optionals["event"], notices.HELD)
        body = [block["content"][0]["text"] for block in item.item_body]
        self.assertEqual(body[1:], [APPROVED])
        self.outsider.language = "ja"
        _title, japanese = notices.compose(skill, notices.HELD, self.outsider)
        text = [block["content"][0]["text"] for block in japanese]
        self.assertEqual(len(text), 2)
        self.assertIn("掲載する前に短い確認", text[1])

    def test_the_owner_is_told_which_kind_of_hold_it_is(self):
        skill = self.public()
        self.as_user(self.outsider)
        row = self.client.get(detail(skill.id)).json()["skill"]
        self.assertEqual(row["moderationKind"], "first_review")
        self.assertEqual(row["moderationReason"], APPROVED)

    def test_a_flagged_first_version_keeps_the_scans_reason(self):
        skill = self.public(body_markdown=HOSTILE)
        self.assertEqual(skill.status, STATUS_IN_REVIEW)
        self.assertIn("flagged", skill.moderation_reason)
        self.assertFalse(service.is_first_review_hold(skill))
        self.assertNotIn("hold_reason", OpsAlert.objects.get(key=f"skill:{skill.pk}").detail)
        self.as_user(self.outsider)
        row = self.client.get(detail(skill.id)).json()["skill"]
        self.assertIn("flagged", row["moderationReason"])
        self.assertNotIn("moderationKind", row)

    def test_after_a_restore_later_versions_are_only_scanned(self):
        skill = self.public()
        moderation.restore(self.staff, skill.id)
        self.assertEqual(self.status(skill), STATUS_ACTIVE)
        service.update(self.outsider, skill.id, fields(body_markdown="STEP: better"))
        service.publish(self.outsider, skill.id)
        self.assertEqual(self.status(skill), STATUS_ACTIVE)
        service.update(self.outsider, skill.id, fields(body_markdown=HOSTILE))
        service.publish(self.outsider, skill.id)
        self.assertEqual(self.status(skill), STATUS_IN_REVIEW)
        self.assertIn("flagged", Skill.objects.get(pk=skill.pk).moderation_reason)

    def test_a_restored_skill_that_goes_private_and_public_again_is_not_held(self):
        skill = self.public()
        moderation.restore(self.staff, skill.id)
        service.update(self.outsider, skill.id, fields(visibility="private"))
        service.update(self.outsider, skill.id, fields(visibility="public", accept_terms=True))
        self.assertEqual(self.status(skill), STATUS_ACTIVE)

    def test_going_private_while_held_does_not_get_around_it(self):
        skill = self.public()
        service.update(self.outsider, skill.id, fields(visibility="private"))
        self.assertEqual(self.status(skill), STATUS_IN_REVIEW)
        with self.assertRaises(service.SkillForbidden):
            service.update(self.outsider, skill.id, fields(visibility="public", accept_terms=True))

    def test_publishing_again_while_held_says_why_without_calling_it_a_reason(self):
        skill = self.public()
        with self.assertRaises(service.SkillForbidden) as caught:
            service.publish(self.outsider, skill.id)
        self.assertEqual(str(caught.exception), APPROVED)
        self.assertNotIn("Last decision", self.show(skill))

    def test_a_team_skill_going_public_waits_and_teammates_wait_with_it(self):
        skill = self.skill(self.user2, "team", body_markdown="STEP: fine")
        self.assertEqual(service.get_readable(self.user.pk, skill.id).pk, skill.pk)
        service.update(self.user2, skill.id, fields(visibility="public", accept_terms=True))
        self.assertEqual(self.status(skill), STATUS_IN_REVIEW)
        with self.assertRaises(service.SkillNotFound):
            service.get_readable(self.user.pk, skill.id)

    def test_a_restore_made_before_it_was_ever_public_does_not_skip_the_review(self):
        skill = self.skill(self.user2, "team", body_markdown="STEP: fine")
        Skill.objects.filter(pk=skill.pk).update(status=STATUS_REPORTED_HIDDEN)
        moderation.restore(self.staff, skill.id)
        service.update(self.user2, skill.id, fields(visibility="public", accept_terms=True))
        self.assertEqual(self.status(skill), STATUS_IN_REVIEW)

    def test_a_team_hidden_skill_cannot_spend_its_first_time_public(self):
        skill = self.skill(self.user2, "team", body_markdown="STEP: fine")
        service.set_hidden(self.user, skill.id, True)
        with self.assertRaises(service.SkillForbidden):
            service.update(self.user2, skill.id, fields(visibility="public", accept_terms=True))
        service.set_hidden(self.user, skill.id, False)
        service.update(self.user2, skill.id, fields(visibility="public", accept_terms=True))
        self.assertEqual(self.status(skill), STATUS_IN_REVIEW)

    def test_each_skill_waits_once_even_when_the_author_has_a_listed_one(self):
        first = self.public(slug="first")
        moderation.restore(self.staff, first.id)
        self.assertEqual(self.public(slug="second").status, STATUS_IN_REVIEW)

    def test_team_private_and_official_skills_do_not_wait(self):
        self.assertEqual(self.status(self.skill(self.user2, "team")), STATUS_ACTIVE)
        mine = self.skill(self.user, slug="mine")
        self.assertEqual(self.status(mine), STATUS_ACTIVE)
        official = self.skill(self.outsider, slug="ours")
        Skill.objects.filter(pk=official.pk).update(is_official=True)
        service.update(self.outsider, official.id, fields(visibility="public", accept_terms=True))
        self.assertEqual(self.status(official), STATUS_ACTIVE)

    def test_the_rescan_does_not_list_it(self):
        listed = self.public(slug="listed")
        moderation.restore(self.staff, listed.id)
        waiting = self.public(slug="waiting")
        out = StringIO()
        call_command("skills_moderate", "--rescan", stdout=out)
        self.assertIn("Public skills scanned: 1", out.getvalue())
        self.assertIn("Would be held: 0", out.getvalue())
        self.assertNotIn(str(waiting.pk), out.getvalue())


class OtherRuleTests(FirstReviewBase):
    @override_settings(GENOS_SKILLS_PUBLIC_REVIEW="off")
    def test_off_leaves_the_scan_alone_to_hold(self):
        self.assertEqual(self.public().status, STATUS_ACTIVE)

    @override_settings(GENOS_SKILLS_PUBLIC_REVIEW="first_pubic_version")
    def test_a_misspelled_value_still_reviews(self):
        self.assertEqual(self.public().status, STATUS_IN_REVIEW)

    @override_settings(GENOS_SKILLS_PUBLIC_REVIEW="author_first_skill")
    def test_author_first_skill_stops_holding_once_one_was_let_out(self):
        first = self.public(slug="first")
        self.assertEqual(first.status, STATUS_IN_REVIEW)
        # Nothing of theirs was let out yet, so the second waits too.
        self.assertEqual(self.public(slug="second").status, STATUS_IN_REVIEW)
        moderation.restore(self.staff, first.id)
        self.assertEqual(self.public(slug="third").status, STATUS_ACTIVE)
