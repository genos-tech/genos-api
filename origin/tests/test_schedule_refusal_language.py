"""A schedule's refusals, its failed row and its dashboard note's title are written in the owner's
language (MIP-3945), in each of the app's seven languages; English reads as before."""

from __future__ import annotations

from unittest import mock

from origin.models.common.user_models import CustomUser
from origin.services import dashboard_page, html_notes, schedule_error_words, schedules
from origin.services.report_words import LOCALES, Words
from origin.services.schedule_jobs import ai_dashboard
from origin.tests.test_schedule_views import LIST, ScheduleViewBase

OTHERS = LOCALES[1:]

# What saving, editing or "Run now" can answer to the schedule form and its buttons.
REFUSALS = (
    "A schedule needs a name.",
    "The name is too long: at most 100 characters.",
    "That time has already passed, so the schedule would never run. Pick a later date.",
    "You already have 'Morning' every Monday to Friday at 09:00, which does the same thing.",
    'You already have "Ken\'s" on the 1st of every month at 09:00, which does the same thing.',
    "You already have 'Morning' once, on 2026-12-30 at 09:00, which does the same thing.",
    "You already have a schedule called 'Morning' (every day at 09:00). Pick a different name.",
    "This schedule ran a moment ago. Try again in 42 seconds.",
    "This report uses AI each time it runs, and you have already run it by hand 3 times today. "
    "It still runs on its schedule. Turn off its AI sentences to run it as often as you like.",
    "You have run schedules by hand 30 times this hour. Try again next hour. They still run at "
    "their set times.",
    "Run now is unavailable for a moment. Try again shortly.",
    "This schedule is running right now. Try again in a minute.",
    "This schedule is still marked as running: a run that started at 09:00 has not finished. You "
    "can run it again at 09:30.",
    "This schedule is running: a run that started at 09:00 has not finished. Its report arrives "
    "in your Inbox (or the chat) when it is done. If that run stopped, you can run it again in "
    "about a minute.",
    "Genos is busy making other reports. Try again in a minute.",
    "The report could not be started. Try again in a minute.",
    "The report could not be made. Try again.",
    "Schedule not found.",
    "You are not a member of this team, so you cannot schedule jobs in it.",
    "Skills are not available right now.",
    "That skill was not found, or you may not run it.",
    "Run this skill once in Genos and confirm it before you schedule it: nobody is there to "
    "confirm it when the schedule runs.",
    "This skill has no published version yet. Share it with your team to publish one, then "
    "schedule it.",
    "Install `/weekly` from Team skills first, then run it.",
    "Install `/weekly` from the Genos Hub first, then run it.",
    "`input` is too long: at most 1000 characters.",
    "You can keep 10 dashboard schedules, and you have that many. Delete one you no longer need "
    "first.",
    "This dashboard's note is already saved in another place. Delete the schedule to save a new "
    "page somewhere else, or move the note itself.",
    "A milestone dashboard needs `milestone_id`.",
    "A project dashboard needs `project_id`.",
)


class TestRefusalSentences(ScheduleViewBase):
    def test_each_is_said_in_every_language(self):
        for english in REFUSALS:
            self.assertEqual(schedule_error_words.translate("en", english), english)
            for locale in OTHERS:
                said = schedule_error_words.translate(locale, english)
                with self.subTest(locale=locale, english=english):
                    self.assertNotEqual(said, english)
                    self.assertNotIn("Try again", said)
                    self.assertNotIn("{", said)

    def test_the_member_s_own_words_are_kept(self):
        said = schedule_error_words.translate(
            "ja",
            "You already have a schedule called '朝 {0}' (every day at 09:00). Pick a different name.",
        )
        self.assertIn("朝 {0}", said)

    def test_a_refused_save_answers_in_the_member_s_language(self):
        CustomUser.objects.filter(pk=self.user.pk).update(language="ja")
        self.create()
        res = self.client.post(LIST, self.body(timeOfDay="10:00"), format="json")
        self.assertEqual(res.status_code, 400)
        self.assertEqual(
            res.data["error"],
            schedule_error_words.translate(
                "ja",
                "You already have a schedule called 'Morning' (every Monday to Friday at 09:00). "
                "Pick a different name.",
            ),
        )
        self.assertTrue(res.data["error"].startswith("「Morning」"))

    def test_an_unknown_schedule_answers_in_the_member_s_language(self):
        CustomUser.objects.filter(pk=self.user.pk).update(language="fr")
        res = self.client.post(f"{LIST}00000000-0000-0000-0000-000000000000/run/{self.q}")
        self.assertEqual(res.status_code, 404)
        self.assertEqual(
            res.data["error"], schedule_error_words.translate("fr", "Schedule not found.")
        )


class TestUnexpectedError(ScheduleViewBase):
    NAMES = ("ValueError", "RuntimeError", "DoesNotExist", "ClientError 429 RESOURCE_EXHAUSTED")

    def test_a_type_name_is_never_shown(self):
        for locale in LOCALES:
            for name in self.NAMES:
                with self.subTest(locale=locale, name=name):
                    self.assertEqual(
                        schedule_error_words.translate(locale, name),
                        schedule_error_words.translate(locale, schedules.RUN_ERROR_SENTENCE),
                    )
        for locale in OTHERS:
            self.assertNotEqual(
                schedule_error_words.translate(locale, "ValueError"), schedules.RUN_ERROR_SENTENCE
            )

    def test_a_failed_run_says_a_sentence_and_logs_the_type(self):
        CustomUser.objects.filter(pk=self.user.pk).update(language="es")
        made = self.create()
        with (
            mock.patch.object(
                schedules.schedule_delivery, "deliver", side_effect=ValueError("secret words")
            ),
            self.assertLogs("origin.schedules", "WARNING") as logs,
        ):
            res = self.client.post(f"{LIST}{made['id']}/run/{self.q}")
        self.assertEqual(
            res.data["error"],
            schedule_error_words.translate("es", schedules.RUN_ERROR_SENTENCE),
        )
        self.assertIn("ValueError", "".join(logs.output))
        self.assertNotIn("secret words", "".join(logs.output))


class TestPageSaveRefusals(ScheduleViewBase):
    """The sentences the HTML note service itself writes, cut as a dashboard run keeps them."""

    def _refusal(self, call) -> str:
        try:
            call()
        except Exception as exc:  # noqa: BLE001
            return str(exc)[:200]
        self.fail("not refused")

    def test_each_is_said_in_every_language(self):
        from origin.services import html_note_limits as limits

        row = limits.HTML_NOTE_LIMITS[limits.REQUIRED_TIER]
        with mock.patch.object(limits, "storage_used", return_value=row.max_storage_bytes):
            full = self._refusal(
                lambda: limits.check_storage(self.user.pk, row, new_bytes=10, replacing=True)
            )
        with mock.patch.object(html_notes.cache, "incr", return_value=999):
            rate = self._refusal(lambda: html_notes.check_rate(self.user.pk, 30))
        for english in (
            full,
            rate,
            self._refusal(lambda: html_notes.check_size("x" * 4096, 1024)),
            "You've created all 100 notes for this month. Upgrade your plan to keep going.",
            "Not authorized to edit note 12. You must be the owner, have editor permission on it"
            ", or be a member of the project or chat it belongs to.",
            "Failed to save the page (ref ab12cd). Nothing was changed.",
            "Failed to save the page (ref ab12cd). Nothing was created.",
            limits.not_on_plan_message("free")[:200],
            f"{limits.not_on_plan_message('free')} Dashboards are saved as HTML notes, so this "
            "report needs a Core plan.",
        ):
            for locale in OTHERS:
                said = schedule_error_words.translate(locale, english)
                with self.subTest(locale=locale, english=english):
                    self.assertNotEqual(said, english)
                    self.assertLessEqual(len(said), 200)


def _dashboard(locale: str, kind: str = "milestone") -> dict:
    return {
        "title": {"milestone": "Milestone dashboard: Launch", "mine": "My progress"}[kind],
        "kind": kind,
        "name": "Launch" if kind == "milestone" else "",
        "subtitle": "Last 30 days, as of 2026-12-26",
        "stats": [{"label": "overdue", "value": "2"}, {"label": "closed", "value": "5"}],
        "series": [],
        "lists": [],
        "blocks": [],
        "locale": locale,
        "today": "2026-12-26",
        "days": 30,
    }


class TestDashboardNoteWords(ScheduleViewBase):
    def test_the_note_s_title_and_summary_are_in_the_page_s_language(self):
        for locale in LOCALES:
            for kind in ("milestone", "mine"):
                words = Words(locale)
                html, title, summary = dashboard_page.render(_dashboard(locale, kind))
                want = (
                    words("dash_mine") if kind == "mine" else words("dash_milestone", name="Launch")
                )
                with self.subTest(locale=locale, kind=kind):
                    self.assertEqual(title, want)
                    self.assertIn(f"<title>{want.replace(chr(39), '&#x27;')}</title>", html)
                    self.assertIn(words("dash_days", n=30, date="2026-12-26"), summary)
                    self.assertIn(words("number", value="2", label=words("st_overdue")), summary)
                    # The title is the one the report and its chat notice use.
                    self.assertEqual(
                        ai_dashboard.report_of(_dashboard(locale, kind))["title"], title
                    )

    def test_english_reads_as_before(self):
        _html, title, summary = dashboard_page.render(_dashboard("en"))
        self.assertEqual(title, "Milestone dashboard: Launch")
        self.assertEqual(summary, "Last 30 days, as of 2026-12-26. 2 overdue, 5 closed.")

    def test_a_skill_s_own_words_are_kept(self):
        page = {**_dashboard("ja"), "kind": "skill", "title": "Sales", "subtitle": "Q4"}
        _html, title, summary = dashboard_page.render(page)
        self.assertEqual(title, "Sales")
        self.assertEqual(summary, "Q4。2 overdue、5 closed。")
