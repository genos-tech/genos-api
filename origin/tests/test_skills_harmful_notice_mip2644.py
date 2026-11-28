"""MIP-2644: a run in a connected AI app is logged, and a harmful takedown tells the people who
installed or ran the skill, once, without a word about who reported it."""

from __future__ import annotations

from io import StringIO

from django.core.management import call_command

from origin.models.common.inbox_models import InboxItems
from origin.models.skills.skill_models import Skill, SkillRunLog
from origin.services.skills import hub, mcp, moderation, notices, run, service
from origin.tests.test_skills_confirm import ConfirmBase


class Base(ConfirmBase):
    auto_confirm = True

    def setUp(self):
        super().setUp()
        self.public = self.outside_skill()  # installed by self.user

    def mcp_run(self, user=None):
        return mcp.run_instructions((user or self.user).pk, self.team_id, str(self.public.id))

    def take_down(self, harmful=True, reason="Reported by Pat: leaks notes"):
        with self.captureOnCommitCallbacks(execute=True):
            moderation.take_down(self.staff, self.public.id, reason, harmful=harmful)

    def told(self, user):
        return InboxItems.objects.filter(
            receiver=user, item_optionals__event=notices.REMOVED_HARMFUL
        )


class McpRunLogTests(Base):
    def test_a_run_in_a_connected_app_writes_a_row_and_is_not_a_hub_use(self):
        self.mcp_run()
        row = SkillRunLog.objects.get()
        self.assertEqual((row.user_id, row.surface, row.version_no), (self.user.pk, "mcp", 1))
        self.assertEqual(Skill.objects.get(pk=self.public.pk).run_count_30d, 0)
        hub.refresh_run_counts()
        self.assertEqual(Skill.objects.get(pk=self.public.pk).run_count_30d, 0)

    def test_an_app_run_does_not_stop_a_later_ask_from_counting(self):
        self.user.is_email_verified = True
        self.user.ts_created_at = self.user.ts_created_at.replace(year=2000)
        self.user.save()
        self.mcp_run()
        run.record_use(self.user, run.resolve(self.user, self.team_id, {"id": str(self.public.id)}))
        self.assertEqual(Skill.objects.get(pk=self.public.pk).run_count_30d, 1)
        hub.refresh_run_counts()
        self.assertEqual(Skill.objects.get(pk=self.public.pk).run_count_30d, 1)

    def test_a_refused_run_writes_nothing(self):
        self.take_down()
        with self.assertRaises(mcp.McpSkillError):
            self.mcp_run()
        self.assertFalse(SkillRunLog.objects.exists())


class HarmfulNoticeTests(Base):
    def test_installers_and_people_who_ran_it_are_told_once(self):
        self.mcp_run()  # the installer also ran it: still one notice
        service.install(self.user2, self.public.id)
        self.mcp_run(self.user2)
        service.uninstall(self.user2, self.public.id)  # ran it, no longer installed
        self.take_down()
        self.take_down()
        for user in (self.user, self.user2):
            self.assertEqual(self.told(user).count(), 1, user.username)
        self.assertEqual(self.told(self.third).count(), 0, "never installed or ran it")
        self.assertEqual(self.told(self.outsider).count(), 0, "the author has their own notice")

    def test_the_notice_names_no_reporter_and_not_the_operators_reason(self):
        self.take_down()
        item = self.told(self.user).get()
        text = str(item.item_body)
        self.assertIn(f"/{self.public.slug}", text)
        self.assertNotIn("Pat", text)
        self.assertNotIn("leaks notes", text)
        self.assertIsNone(item.sender_id)

    def test_a_takedown_that_is_not_harmful_tells_no_user_until_marked_harmful(self):
        self.take_down(harmful=False)
        self.assertEqual(self.told(self.user).count(), 0)
        self.take_down(harmful=True)
        self.assertEqual(self.told(self.user).count(), 1)

    def test_show_prints_counts_of_installs_and_runs_by_surface(self):
        self.mcp_run()
        self.mcp_run()
        out = StringIO()
        call_command("skills_moderate", "--show", str(self.public.id), stdout=out)
        self.assertIn("Installs: 1", out.getvalue())
        self.assertIn("mcp 2 by 1 account(s)", out.getvalue())
        self.assertNotIn(self.user.username, out.getvalue())
