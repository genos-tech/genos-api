"""The built-in scheduled reports and a failed schedule's error line are written in the schedule
owner's language (MIP-3936), in each of the app's seven languages; English reads as before."""

from __future__ import annotations

from datetime import timedelta
from string import Formatter

from origin.models.common.schedule_models import MemberSchedule
from origin.models.common.team_models import TeamMembers
from origin.models.task.milestone_models import MilestoneMaster
from origin.search_engine.agent.languages import LANGUAGE_NAMES
from origin.services import (
    schedule_audience,
    schedule_delivery,
    schedule_error_words,
    schedule_message,
    schedules,
)
from origin.services.report_words import _ROWS, LOCALES, Words
from origin.services.schedule_jobs import ai_dashboard, chat_catch_up
from origin.tests.test_schedule_jobs import JobBase
from origin.tests.test_schedule_team_jobs import TeamJobsBase

OVERDUE = {
    "en": "Overdue",
    "ja": "締切超過",
    "es": "Vencidas",
    "fr": "En retard",
    "zh": "已逾期",
    "ar": "متأخرة",
    "hi": "अतिदेय",
}
# (title start, a heading, a phrase of the summary) as a person reads them, per language.
TODAY = {
    "en": ("What to do today, ", "Start with", "5 overdue."),
    "ja": ("今日やること(", "まず着手", "締切超過5件。"),
    "es": ("Qué hacer hoy, ", "Empieza por", "vencidas: 5."),
    "fr": ("À faire aujourd'hui, ", "Commencez par", "en retard : 5."),
    "zh": ("今天要做什么（", "从这些开始", "逾期 5。"),
    "ar": ("ما يجب فعله اليوم، ", "ابدأ بـ", "متأخرة: 5."),
    "hi": ("आज क्या करें, ", "इनसे शुरू करें", "अतिदेय: 5।"),
}
LEFT = {
    "en": ("What is left from the last 7 days, ", "Still open from last time", "1 task still open"),
    "ja": ("直近7日間の残り(", "引き続き未完了", "未完了タスク1件"),
    "es": ("Lo que queda de los últimos 7 días, ", "Siguen abiertas", "1 tarea aún abierta"),
    "fr": ("Ce qui reste : les 7 derniers jours, ", "Toujours ouvertes", "1 tâche encore ouverte"),
    "zh": ("最近 7 天遗留事项（", "仍未完成", "1 个任务仍未完成"),
    "ar": ("ما تبقّى من آخر 7 أيام، ", "ما زالت مفتوحة", "مهام ما زالت مفتوحة: 1"),
    "hi": ("पिछले 7 दिन का बचा काम, ", "अब भी खुले", "1 टास्क अब भी खुले"),
}
DID = {
    "en": ("What you did today, ", "Tasks", "1 comment"),
    "ja": ("今日の活動(", "タスク", "コメント1件"),
    "es": ("Lo que hiciste hoy, ", "Tareas", "1 comentario"),
    "fr": ("Ce que vous avez fait aujourd'hui, ", "Tâches", "1 commentaire"),
    "zh": ("你今天做了什么（", "任务", "1 条评论"),
    "ar": ("ما أنجزته اليوم، ", "المهام", "التعليقات: 1"),
    "hi": ("आपने आज क्या किया, ", "टास्क", "1 टिप्पणी"),
}
MILESTONE = {
    "en": ("Milestone: Launch", "Where it stands", "1 task changed in the last 7 days; 1 in all."),
    "ja": ("マイルストーン: Launch", "現在の状況", "直近7日間でタスク1件を変更。全1件。"),
    "es": ("Hito: Launch", "Estado actual", "Cambios en 7 días: 1 tarea; 1 en total."),
    "fr": ("Jalon : Launch", "Où ça en est", "Modifiées sur 7 jours : 1 tâche ; 1 au total."),
    "zh": ("里程碑：Launch", "当前进展", "最近 7 天内更改了 1 个任务；共 1 个。"),
    "ar": ("المعلم: Launch", "الوضع الحالي", "تغيّرت خلال آخر 7 أيام: المهام: 1؛ الإجمالي 1."),
    "hi": ("माइलस्टोन: Launch", "मौजूदा स्थिति", "पिछले 7 दिन में बदले: 1 टास्क; कुल 1।"),
}
PROJECT = {
    "en": ("Project: ", "Done", "1 done in the last 7 days."),
    "ja": ("プロジェクト: ", "完了", "直近7日間: 完了1件。"),
    "es": ("Proyecto: ", "Terminadas", "En 7 días: terminadas: 1."),
    "fr": ("Projet : ", "Terminées", "Sur 7 jours : terminées : 1."),
    "zh": ("项目：", "已完成", "最近 7 天：完成 1。"),
    "ar": ("المشروع: ", "منجزة", "خلال آخر 7 أيام: منجزة: 1."),
    "hi": ("प्रोजेक्ट: ", "पूरे", "पिछले 7 दिन में: पूरे: 1।"),
}
TEAM = {
    "en": ("Team activity", "Projects", "1 task closed, 1 new task in the last 7 days."),
    "ja": ("チームの活動", "プロジェクト", "直近7日間: 完了タスク1件、新規タスク1件。"),
    "es": ("Actividad del equipo", "Proyectos", "En 7 días: 1 tarea cerrada, 1 tarea nueva."),
    "fr": ("Activité de l'équipe", "Projets", "Sur 7 jours : 1 tâche fermée, 1 nouvelle tâche."),
    "zh": ("团队动态", "项目", "最近 7 天：1 个任务已关闭，1 个新任务。"),
    "ar": ("نشاط الفريق", "المشاريع", "خلال آخر 7 أيام: مهام أُغلقت: 1، مهام جديدة: 1."),
    "hi": ("टीम गतिविधि", "प्रोजेक्ट", "पिछले 7 दिन में: 1 टास्क बंद, 1 नए टास्क।"),
}
CHATS = {
    "en": ("Group chat catch-up", "Busy group chats", "1 busy group chat in the last 24 hours."),
    "ja": (
        "グループチャットのまとめ",
        "活発なグループチャット",
        "直近24時間: 活発なグループチャット1件。",
    ),
    "es": (
        "Resumen de chats de grupo",
        "Chats de grupo activos",
        "En 24 horas: 1 chat de grupo activo.",
    ),
    "fr": (
        "Point sur les discussions de groupe",
        "Discussions de groupe actives",
        "Sur 24 heures : 1 discussion de groupe active.",
    ),
    "zh": ("群聊速览", "活跃的群聊", "最近 24 小时：1 个活跃群聊。"),
    "ar": (
        "متابعة المحادثات الجماعية",
        "محادثات جماعية نشطة",
        "خلال آخر 24 ساعة: محادثات جماعية نشطة: 1.",
    ),
    "hi": ("ग्रुप चैट का हाल", "सक्रिय ग्रुप चैट", "पिछले 24 घंटे में: 1 सक्रिय ग्रुप चैट।"),
}
GONE = {
    "en": "That job no longer exists.",
    "ja": "このジョブはもう存在しません。",
    "es": "Ese trabajo ya no existe.",
    "fr": "Cette tâche planifiée n'existe plus.",
    "zh": "该作业已不存在。",
    "ar": "لم تعد هذه المهمة المجدولة موجودة.",
    "hi": "वह जॉब अब मौजूद नहीं है।",
}


def _fields(text: str) -> set[str]:
    return {name for _, name, _, _ in Formatter().parse(text) if name}


def headings(report):
    return [s["heading"] for s in report["sections"]]


class Speaks:
    def speak(self, code):
        self.user.language = code
        self.user.save(update_fields=["language"])

    def check(self, expected, run):
        self.assertEqual(set(expected), set(LANGUAGE_NAMES))
        for code, (title, heading, summary) in expected.items():
            with self.subTest(code):
                self.speak(code)
                report = run()
                self.assertTrue(report["title"].startswith(title), report["title"])
                self.assertIn(heading, headings(report))
                self.assertIn(summary, report["summary"])


class TestTheTables(JobBase):
    def test_every_line_is_in_every_language_with_the_same_placeholders(self):
        self.assertEqual(set(LOCALES), set(LANGUAGE_NAMES))
        for key, row in _ROWS.items():
            with self.subTest(key):
                self.assertEqual(len(row), len(LOCALES))
                for line in row:
                    if line is None:
                        self.assertTrue(key.endswith("_one"), key)
                    else:
                        self.assertEqual(_fields(line), _fields(row[0]))

    def test_arabic_counts_a_few_days_and_hours_with_the_plural_noun(self):
        words = Words("ar")
        self.assertEqual(words("span_days", n=7), "7 أيام")
        self.assertEqual(words("span_days", n=30), "30 يومًا")
        self.assertEqual(words("span_hours", n=24), "24 ساعة")
        self.assertEqual(words("h_changed_hours", n=6), "تغييرات آخر 6 ساعات")

    def test_an_error_is_translated_and_fits_the_row(self):
        sentences = [
            schedules.RUN_STOPPED_SENTENCE,
            schedules.RUN_TOO_LONG_SENTENCE,
            schedule_delivery.MESSAGE_CHAT_GONE,
            schedule_delivery.NOTE_NOT_SHARED,
            schedule_message.EMPTY,
            schedule_message.SHAPE,
            schedule_message.FILES,
            schedule_message.TOO_LONG,
            chat_catch_up.NOT_PICKABLE,
            ai_dashboard.SKILL_OWNER_ONLY,
            ai_dashboard.NOT_EVERYONE_ON_PROJECT,
            *(
                getattr(schedule_audience, name)
                for name in (
                    "NOT_FOUND MESSAGE_NEEDS_CHAT MESSAGE_KIND MESSAGE_ARCHIVED MESSAGE_EXTERNAL "
                    "ARCHIVED KIND PUBLIC EXTERNAL AI_NOT_ALONE ABOUT_YOU NO_PROJECT NOT_TEAM "
                    "NOT_EVERYONE_IN_CHAT NOT_EVERYONE NOTE_PLACE_NOT_FOUND NOTE_TOO_MANY"
                ).split()
            ),
        ]
        for code in LANGUAGE_NAMES:
            for sentence in sentences:
                with self.subTest(f"{code} {sentence[:30]}"):
                    said = schedule_error_words.translate(code, sentence)
                    if code == "en":
                        self.assertEqual(said, sentence)
                    else:
                        self.assertNotEqual(said, sentence)
                        self.assertLessEqual(len(said), schedules.MAX_ERROR_CHARS)
        for row in schedule_error_words._ROWS:
            for line in row[1:]:
                self.assertLessEqual(len(line), schedules.MAX_ERROR_CHARS, line)

    def test_a_sentence_with_a_name_or_number_and_one_that_is_not_listed(self):
        translate = schedule_error_words.translate
        self.assertEqual(translate("ja", "Project 7 not found."), "プロジェクト7が見つかりません。")
        self.assertEqual(
            translate(
                "es",
                "`/notes` is not installed, so this schedule did not run. Install it from Team "
                "skills and it runs again at its next time.",
            ),
            "`/notes` no está instalada, así que no se ejecutó. Instálala y volverá a ejecutarse "
            "a su próxima hora.",
        )
        self.assertEqual(translate("ja", "A skill's own words."), "A skill's own words.")


class TestPersonalReports(Speaks, JobBase):
    def overdue(self):
        return self.make_task("Late one", due_date=self.local_today() - timedelta(days=1))

    def test_what_to_do_today(self):
        for _ in range(5):
            self.overdue()
        self.check(TODAY, lambda: self.run_job("what_to_do_today"))
        for code, heading in OVERDUE.items():
            with self.subTest(code):
                self.speak(code)
                self.assertIn(heading, headings(self.run_job("what_to_do_today")))

    def test_what_to_do_today_says_its_rows_in_the_language_too(self):
        task = self.overdue()
        self.activity(task, self.user2, "status_changed", "Open", "WIP", at=self.ago(hours=1))
        self.speak("ja")
        report = self.run_job("what_to_do_today")
        row = self.row(report, self.task_link(task))
        self.assertIn("1日超過", row["text"])
        for english in ("day late", "overdue by", "from others since", "status:"):
            self.assertNotIn(english, str(report["sections"]))

    def test_what_is_left(self):
        task = self.make_task("Unfinished")
        self.activity(task, self.user, "status_changed", "Open", "WIP", at=self.ago(days=1))
        self.check(LEFT, lambda: self.run_job("what_is_left"))

    def test_what_you_did(self):
        task = self.make_task("Mine")
        self.comment(task, self.user, at=self.now - timedelta(hours=1))
        self.check(DID, lambda: self.run_job("what_you_did"))
        self.speak("ja")
        self.assertNotIn("commented", str(self.run_job("what_you_did")["sections"]))

    def test_milestone_updates(self):
        milestone = MilestoneMaster.objects.create(
            team=self.team, project=self.project, title="Launch", reporter=self.user
        )
        task = self.make_task("Ship", milestone=milestone)
        self.activity(task, self.user2, "status_changed", "Open", "WIP", at=self.ago(hours=2))
        self.check(
            MILESTONE,
            lambda: self.run_job("milestone_updates", milestone_id=milestone.milestone_id),
        )

    def test_project_updates(self):
        task = self.make_task("Shipped", status="Closed")
        self.activity(task, self.user2, "status_changed", "Open", "Closed", at=self.ago(hours=2))
        self.check(
            PROJECT,
            lambda: self.run_job("project_updates", project_id=self.project.project_id),
        )


class TestTeamReports(Speaks, TeamJobsBase):
    def test_team_activity_in_a_chat_is_in_the_owners_language(self):
        task = self.make_task("Done one", assignee=self.user2, status="Closed")
        self.activity(
            task, self.user2, "status_changed", "Open", "Closed", at=self.now - timedelta(hours=2)
        )
        TeamMembers.objects.update(ts_joined_at=self.now - timedelta(days=90))
        self.user2.language = "fr"
        self.user2.save(update_fields=["language"])
        self.check(TEAM, lambda: self.run_job("team_activity"))

    def test_chat_catch_up(self):
        channel = self.gm(self.user, self.user2, title="Launch room")
        for i in range(3):
            self.message(channel, self.user, seq=i + 1)
        self.check(CHATS, lambda: self.run_job("chat_catch_up"))


class TestDeliveredWords(Speaks, JobBase):
    def test_a_dashboards_report(self):
        dashboard = {
            "title": "Project dashboard: Apollo",
            "kind": "project",
            "name": "Apollo",
            "subtitle": "Last 30 days, as of 2026-01-02",
            "days": 30,
            "today": "2026-01-02",
            "stats": [{"label": "tasks", "value": "4"}],
            "lists": [{"heading": "Recently closed", "rows": ["APO-1 · Ship"]}],
        }
        report = ai_dashboard.report_of({**dashboard, "locale": "en"})
        self.assertEqual(report["title"], "Project dashboard: Apollo")
        self.assertEqual(report["summary"], "Last 30 days, as of 2026-01-02: 4 tasks.")
        self.assertEqual(headings(report), ["Numbers", "Recently closed"])
        for code in LANGUAGE_NAMES:
            with self.subTest(code):
                words = Words(code)
                report = ai_dashboard.report_of({**dashboard, "locale": code})
                self.assertEqual(report["title"], words("dash_project", name="Apollo"))
                self.assertEqual(headings(report), [words("h_numbers"), words("h_recently_closed")])
                if code != "en":
                    self.assertNotIn("Last 30 days", report["summary"])
                    self.assertNotIn("dashboard", report["title"].split(":")[0].split())

    def test_the_lines_delivery_adds(self):
        body = {
            "title": "T",
            "text": "S",
            "stats": [{"key": "gone_quiet", "count": 2, "emoji": "💤"}],
            "sections": [],
        }
        expected = {
            "en": ("gone quiet", "Nothing to report.", "Dashboard page"),
            "ja": ("動きなし", "報告することはありません。", "ダッシュボードのページ"),
            "es": ("sin actividad", "Nada que informar.", "Página del panel"),
            "fr": ("sans activité", "Rien à signaler.", "Page du tableau de bord"),
            "zh": ("无动静", "没有可报告的内容。", "看板页面"),
            "ar": ("خاملة", "لا شيء للإبلاغ عنه.", "صفحة لوحة المعلومات"),
            "hi": ("शांत", "रिपोर्ट करने को कुछ नहीं।", "डैशबोर्ड पेज"),
        }
        for code, (stat, nothing, page) in expected.items():
            with self.subTest(code):
                blocks = schedule_delivery.chat_blocks(body, code)
                self.assertIn(f"💤 {stat} 2", str(blocks))
                cleaned = schedule_delivery.clean_report({"sections": []}, "n", code)
                self.assertEqual(cleaned["text"], nothing)
                self.assertEqual(
                    schedule_delivery.pointer_body("t", "/workspace/x", code)["text"], page
                )


class TestTheErrorLine(Speaks, JobBase):
    def gone(self):
        sched = schedules.create(
            self.ctx,
            name="x",
            job="what_you_did",
            params={},
            frequency="daily",
            time_of_day="09:00",
        )
        MemberSchedule.objects.filter(pk=sched.pk).update(job="no_such_job")
        return sched

    def test_run_now_keeps_and_returns_it_in_the_owners_language(self):
        sched = self.gone()
        for n, (code, sentence) in enumerate(GONE.items()):
            with self.subTest(code):
                self.speak(code)
                out = schedules.run_now(self.ctx, sched.pk, now=self.now + timedelta(minutes=5 * n))
                self.assertEqual(out["error"], sentence)
                sched.refresh_from_db()
                self.assertEqual(sched.last_error, sentence)

    def test_the_tick_keeps_it_in_the_owners_language(self):
        sched = self.gone()
        self.speak("ja")
        MemberSchedule.objects.filter(pk=sched.pk).update(next_run_at=self.now)
        schedules.run_due(now=self.now + timedelta(minutes=1))
        sched.refresh_from_db()
        self.assertEqual(sched.last_error, GONE["ja"])

    def test_a_hand_run_that_died(self):
        sched = self.gone()
        self.speak("es")
        claim = self.now - timedelta(minutes=10)
        MemberSchedule.objects.filter(pk=sched.pk).update(
            claimed_at=claim, heartbeat_at=claim, next_run_at=None
        )
        self.assertEqual(schedules.fail_stale_hand_runs(self.now), 1)
        sched.refresh_from_db()
        self.assertEqual(
            sched.last_error,
            schedule_error_words.translate("es", schedules.RUN_STOPPED_SENTENCE),
        )
