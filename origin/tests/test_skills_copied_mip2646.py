"""MIP-2646: a copy of an outside author's skill keeps its origin.

* OriginMarkTests     which copies are marked: a stranger's public skill, and every copy of the copy.
* CopyConfirmTests    whoever runs a marked copy reads it and confirms first (the owner once,
                      anybody else once per version); the card says what a yes allows.
* PublicSwitchTests   `GENOS_SKILLS_PUBLIC` off stops a marked copy for everybody.
* BackfillTests       the migration marks the copies made before this.
"""

from __future__ import annotations

from importlib import import_module

from django.apps import apps
from django.test import override_settings

from origin.models.skills.skill_models import Skill, SkillRunConfirmation
from origin.services.skills import mcp, run, service
from origin.tests.test_skills_confirm import ConfirmBase


class CopyBase(ConfirmBase):
    def stranger_skill(self, **over):
        over.setdefault("tool_level", "act")
        return self.skill(self.outsider, "public", **over)

    def my_copy(self, source=None):
        return service.copy(self.user, (source or self.stranger_skill()).id, self.team_id)

    def share_with_team(self, skill):
        service.update(self.user, skill.id, service.Fields(visibility="team"))


class OriginMarkTests(CopyBase):
    def test_a_copy_of_a_strangers_public_skill_is_marked_and_so_is_a_copy_of_the_copy(self):
        first = self.my_copy()
        self.assertIsNotNone(Skill.objects.get(pk=first.pk).outside_source_at)
        second = service.copy(self.user, first.id, self.team_id)
        self.assertEqual(Skill.objects.get(pk=second.pk).outside_source_at, first.outside_source_at)
        self.share_with_team(first)
        theirs = service.copy(self.user2, first.id, self.team_id)
        self.assertIsNotNone(Skill.objects.get(pk=theirs.pk).outside_source_at)

    def test_own_team_and_official_sources_are_not_marked(self):
        mine = self.skill(self.user, "public", slug="mine-public")
        team = self.skill(self.user2, "team", slug="team-skill")
        official = self.skill(self.outsider, "public", slug="official-one")
        Skill.objects.filter(pk=official.pk).update(is_official=True)
        for source in (mine, team, official):
            copied = service.copy(self.user, source.id, self.team_id)
            self.assertIsNone(Skill.objects.get(pk=copied.pk).outside_source_at, source.slug)


class CopyConfirmTests(CopyBase):
    def test_the_owner_reads_and_confirms_once_then_it_runs_as_their_own(self):
        copied = self.my_copy()
        resp, got = self.ask({"id": str(copied.id)})
        self.assertEqual(resp.status_code, 409, getattr(resp, "content", b""))
        body = resp.json()
        self.assertEqual(
            (body["code"], body["versionNo"], body["copied"], body["outside"], body["harmful"]),
            ("skill_needs_confirmation", 0, True, False, False),
        )
        self.assertNotIn("kwargs", got, "the agent was never started")

        self.as_user(self.user)
        card = self.client.get(self.card_url(copied)).json()["card"]
        self.assertEqual(
            (card["copied"], card["outside"], card["confirmed"], card["mayPropose"]),
            (True, False, False, []),
        )
        self.assertEqual(self.confirm(copied, 0)["copied"], True)
        resolved = run.resolve(self.user, self.team_id, {"id": str(copied.id)})
        self.assertEqual(resolved.author, run.AUTHOR_YOU)
        # One yes: their own edits do not ask again.
        service.update(self.user, copied.id, service.Fields(body_markdown="STEP: mine now"))
        resp, _ = self.ask({"id": str(copied.id)})
        self.assertEqual(resp.status_code, 200, getattr(resp, "content", b""))

    def test_a_team_share_of_the_copy_asks_the_teammate_for_each_version(self):
        copied = self.my_copy()
        self.confirm(copied, 0)
        self.share_with_team(copied)
        service.install(self.user2, copied.id)
        resp, _ = self.ask({"id": str(copied.id)}, user=self.user2)
        self.assertEqual(resp.status_code, 409, "the owner's yes is not the teammate's")
        self.assertEqual((resp.json()["copied"], resp.json()["versionNo"]), (True, 1))
        self.confirm(copied, 1, user=self.user2)
        resp, _ = self.ask({"id": str(copied.id)}, user=self.user2)
        self.assertEqual(resp.status_code, 200, getattr(resp, "content", b""))

        self.publish_v2(copied)
        self.assertTrue(service.update_diff(self.user2, copied.id)["needsConfirmation"])
        service.accept_update(self.user2, copied.id)
        resp, _ = self.ask({"id": str(copied.id)}, user=self.user2)
        self.assertEqual(resp.status_code, 409, "a new version asks the teammate again")

    def test_the_connected_app_neither_reads_nor_runs_it_before_the_yes(self):
        copied = self.my_copy()
        for call in (mcp.read_skill, mcp.run_instructions):
            with self.assertRaisesMessage(mcp.McpSkillError, "confirm"):
                call(self.user.pk, self.team_id, str(copied.id))
        self.confirm(copied, 0)
        self.assertIn(
            "SKILL RUN",
            mcp.run_instructions(self.user.pk, self.team_id, str(copied.id))["instructions"],
        )

    def test_one_yes_covers_the_published_version_a_schedule_runs(self):
        copied = self.my_copy()
        self.share_with_team(copied)  # publishes version 1
        with self.assertRaises(service.SkillNeedsConfirmation):
            run.resolve(self.user, self.team_id, {"id": str(copied.id)}, published_only=True)
        self.confirm(copied, 0)
        run.resolve(self.user, self.team_id, {"id": str(copied.id)}, published_only=True)
        self.assertEqual(SkillRunConfirmation.objects.filter(skill=copied).count(), 1)


@override_settings(GENOS_SKILLS_PUBLIC=False)
class PublicSwitchOffTests(CopyBase):
    def setUp(self):
        super().setUp()
        with override_settings(GENOS_SKILLS_PUBLIC=True):
            self.copied = self.my_copy()
            self.confirm(self.copied, 0)
            self.share_with_team(self.copied)
            service.install(self.user2, self.copied.id)
            self.confirm(self.copied, 1, user=self.user2)

    def test_nobody_runs_it_and_the_owner_still_opens_it(self):
        for user in (self.user, self.user2):
            for ref in ({"id": str(self.copied.id)}, {"name": self.copied.slug}):
                with self.assertRaises(service.SkillNotFound):
                    run.resolve(user, self.team_id, ref)
            self.assertNotIn(
                str(self.copied.id), [r["id"] for r in run.runnable(user, self.team_id)]
            )
            for call in (mcp.read_skill, mcp.run_instructions):
                with self.assertRaises(mcp.McpSkillError):
                    call(user.pk, self.team_id, str(self.copied.id))
        self.assertEqual(service.get_readable(self.user.pk, self.copied.id).pk, self.copied.pk)
        with self.assertRaises(service.SkillNotFound):
            service.get_readable(self.user2.pk, self.copied.id)
        self.assertFalse(
            Skill.objects.filter(service.visible_to(self.user2.pk), pk=self.copied.pk).exists()
        )

    def test_a_teammate_is_not_told_to_install_it(self):
        service.uninstall(self.user2, self.copied.id)
        with self.assertRaises(service.SkillNotFound):
            run.resolve(self.user2, self.team_id, {"name": self.copied.slug})


class BackfillTests(CopyBase):
    def test_copies_made_before_the_mark_are_marked_down_the_chain(self):
        first = self.my_copy()
        second = service.copy(self.user, first.id, self.team_id)
        own = self.skill(self.user, "public", slug="mine-public")
        own_copy = service.copy(self.user, own.id, self.team_id)
        Skill.objects.update(outside_source_at=None)

        migration = import_module("origin.migrations.0312_skill_outside_source_mip2646")
        migration.mark_existing_copies(apps, None)

        marked = set(
            Skill.objects.filter(outside_source_at__isnull=False).values_list("pk", flat=True)
        )
        self.assertEqual(marked, {first.pk, second.pk})
        self.assertNotIn(own_copy.pk, marked)
