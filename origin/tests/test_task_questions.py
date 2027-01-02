"""MIP-3285: an agent's question to a person is a kind of task comment, answerable anywhere.

Pinned: ask and answer round trip; an answer recorded by another app than the asker; a plain reply
by the decider as the answer; the decider is a project member and defaults to the assignee; only
people who can open the task answer; an answered question is refused; get_task and
list_my_waiting_comments show it; the app's read; query counts do not grow with the questions;
everything is off while `AGENT_QUESTIONS` is off; task status is never touched.
"""

from __future__ import annotations

import json
from datetime import timedelta
from unittest import mock

from django.test import SimpleTestCase, override_settings
from django.utils import timezone

from origin.models.project.prj_models import ProjectMaster, ProjectMembers
from origin.models.task.task_models import TaskComments, TaskMaster
from origin.models.task.task_question_models import TaskQuestion
from origin.search_engine.agent.tools import ToolContext, ToolError
from origin.services import task_questions
from origin.services.task_questions import recommended_option
from origin.tests.test_base import BaseAPITestCase
from origin.views.public.mcp import tools as mcp_tools

URL = "/api/v2/task/questions/open/"


def _unknown(name):
    return ToolError(f"unknown tool {name}")


@override_settings(AGENT_QUESTIONS=True)
class TaskQuestionsTests(BaseAPITestCase):
    def setUp(self):
        super().setUp()
        self.project = ProjectMaster.objects.create(
            team=self.team,
            project_name="P",
            code="PRJ",
            owner=self.user,
            project_system_user=self.user,
        )
        for user in (self.user, self.user2):
            ProjectMembers.objects.create(team=self.team, project=self.project, attendee=user)
        self.outsider = self._make_user("outsider")
        self.task = TaskMaster.objects.create(
            team=self.team,
            project=self.project,
            reporter=self.user2,
            assignee=self.user,
            title="Decide",
            status="WIP",
        )

    def _make_user(self, name):
        from origin.models.common.team_models import TeamMembers
        from origin.models.common.user_models import CustomUser

        user = CustomUser.objects.create_user(
            username=name, email=f"{name}@example.com", password="pw-123456"
        )
        TeamMembers.objects.create(team=self.team, attendee=user)
        return user

    def _ctx(self, user):
        return ToolContext(team_id=str(self.team.team_id), user_id=str(user.id), surface="mcp")

    def _call(self, name, args, user=None, via=None):
        patch = mock.patch(
            "origin.services.task_questions.recorded_via", return_value=via or {"kind": "oauth"}
        )
        with patch:
            res = mcp_tools.call(
                name,
                dict(args),
                self._ctx(user or self.user),
                "write",
                on_unknown_tool=_unknown,
            )
        if res.get("isError"):
            raise ToolError(res["content"][0]["text"])
        return res["structuredContent"]

    def _ask(self, user=None, **question):
        question = {"text": "Ship on Friday?", "options": ["Yes", "No"], **question}
        return self._call(
            "add_comment",
            {"task_id": self.task.task_id, "body_text": "Blocked on a call.", "question": question},
            user=user,
        )

    # -- asking -----------------------------------------------------------------------------

    def test_ask_writes_a_readable_comment_and_a_question(self):
        out = self._ask(recommendation="Yes: tests are green", due_date="2026-12-20")
        q = TaskQuestion.objects.get(task=self.task, comment_id=out["comment_id"])
        self.assertEqual(q.decider_id, self.user.id)  # the assignee, by default
        self.assertEqual(q.options, ["Yes", "No"])
        text = json.dumps(
            TaskComments.objects.get(task=self.task, comment_id=q.comment_id).comment_body
        )
        for part in ("Ship on Friday?", "Recommended", "2026-12-20", "Blocked on a call."):
            self.assertIn(part, text)
        self.assertIn(str(self.user.id), text)  # the decider is @mentioned
        self.task.refresh_from_db()
        self.assertEqual(self.task.status, "WIP")  # status is never touched

    def test_decider_must_be_a_project_member(self):
        with self.assertRaises(ToolError):
            self._ask(decider_id=str(self.outsider.id))
        self.assertFalse(TaskComments.objects.filter(task=self.task).exists())

    def test_decider_can_be_named_and_a_task_without_assignee_needs_one(self):
        self._ask(decider_id=str(self.user2.id))
        self.assertTrue(TaskQuestion.objects.filter(decider=self.user2).exists())
        self.task.assignee = None
        self.task.save()
        with self.assertRaises(ToolError):
            self._ask()

    def test_bad_options_and_dates_are_refused_before_anything_is_written(self):
        for bad in (
            {"options": ["a"] * 7},
            {"options": ["Yes", "yes"]},
            {"due_date": "tomorrow"},
            {"text": ""},
        ):
            with self.assertRaises(ToolError, msg=bad):
                self._ask(**bad)
        self.assertFalse(TaskComments.objects.filter(task=self.task).exists())

    def test_the_tool_says_every_limit_of_a_question(self):
        """A call over a limit costs the whole comment again (MIP-4277)."""
        described = {
            name: spec["description"]
            for name, spec in task_questions.QUESTION_ARG["properties"].items()
        }
        for name, limit in (
            ("text", task_questions.MAX_QUESTION),
            ("options", task_questions.MAX_OPTION),
            ("recommendation", task_questions.MAX_RECOMMENDATION),
        ):
            self.assertIn(f"{limit} characters", described[name])
            with self.assertRaises(ToolError):
                self._ask(**{name: ["x" * (limit + 1)] if name == "options" else "x" * (limit + 1)})
        self.assertIn(f"At most {task_questions.MAX_OPTIONS} choices", described["options"])
        self.assertFalse(TaskComments.objects.filter(task=self.task).exists())

    def test_the_question_argument_is_unknown_while_the_switch_is_off(self):
        with override_settings(AGENT_QUESTIONS=False):
            with self.assertRaises(ToolError):
                self._ask()
            names = {t.name for t in mcp_tools.visible_tools("write")}
            self.assertNotIn("record_question_answer", names)
        self.assertIn("record_question_answer", {t.name for t in mcp_tools.visible_tools("write")})

    # -- answering --------------------------------------------------------------------------

    def _answered(self, **answer):
        asked = self._ask(recommendation="Yes: tests are green")
        self._call(
            "record_question_answer",
            {"task_id": self.task.task_id, "question_comment_id": asked["comment_id"], **answer},
        )
        return self._call("get_task", {"task_id": self.task.task_id})["questions"][0]["answer"]

    def test_the_recommended_choice_alone_reads_as_taking_the_recommendation(self):
        answer = self._answered(choice="Yes")
        self.assertTrue(answer["took_recommendation"])
        self.assertIn("not as their own words", answer["note"])

    def test_words_of_their_own_carry_no_note(self):
        answer = self._answered(choice="Yes", answer_text="The demo is on Friday.")
        self.assertTrue(answer["took_recommendation"])
        self.assertNotIn("note", answer)

    def test_another_choice_is_not_taking_the_recommendation(self):
        answer = self._answered(choice="No")
        self.assertNotIn("took_recommendation", answer)
        self.assertNotIn("note", answer)

    def test_round_trip_answer_by_another_app_shows_where_and_via(self):
        asked = self._ask()
        out = self._call(
            "record_question_answer",
            {
                "task_id": self.task.task_id,
                "question_comment_id": asked["comment_id"],
                "choice": "yes",
                "answered_where": "Claude Code terminal",
            },
            via={"kind": "oauth", "app": "chatgpt"},
        )
        self.assertEqual(out["answered"], "Yes")
        q = TaskQuestion.objects.get(task=self.task, comment_id=asked["comment_id"])
        self.assertEqual(q.answered_by_id, self.user.id)
        self.assertEqual(q.answered_where, "Claude Code terminal")
        self.assertEqual(q.answer_via["app"], "chatgpt")
        self.assertEqual(q.ask_via, {"kind": "oauth"})
        # A short answer comment is posted, so people see it without a new screen.
        self.assertTrue(
            TaskComments.objects.filter(
                task=self.task, comment_id=out["answer_comment_id"]
            ).exists()
        )

    def test_a_plain_reply_by_the_decider_counts(self):
        asked = self._ask()
        reply = TaskComments.objects.create(
            task=self.task,
            sender=self.user,
            comment_id=asked["comment_id"] + 1,
            comment_body=[
                {
                    "type": "paragraph",
                    "content": [{"type": "text", "text": "No, wait", "styles": {}}],
                }
            ],
        )
        # Recorded by the other member's agent: the answer is still the decider's.
        self._call(
            "record_question_answer",
            {
                "task_id": self.task.task_id,
                "question_comment_id": asked["comment_id"],
                "reply_comment_id": reply.comment_id,
            },
            user=self.user2,
        )
        q = TaskQuestion.objects.get(task=self.task, comment_id=asked["comment_id"])
        self.assertEqual(q.answered_by_id, self.user.id)
        self.assertEqual(q.answer_comment_id, reply.comment_id)
        self.assertIn("No, wait", q.answer_text)
        self.assertEqual(q.answer_recorded_by_id, self.user2.id)

    def test_a_reply_by_someone_else_or_earlier_is_refused(self):
        asked = self._ask()
        other = TaskComments.objects.create(
            task=self.task, sender=self.user2, comment_id=asked["comment_id"] + 1, comment_body=[]
        )
        with self.assertRaises(ToolError):
            self._call(
                "record_question_answer",
                {
                    "task_id": self.task.task_id,
                    "question_comment_id": asked["comment_id"],
                    "reply_comment_id": other.comment_id,
                },
            )

    def test_an_answered_question_is_refused_with_who_and_when(self):
        asked = self._ask()
        args = {
            "task_id": self.task.task_id,
            "question_comment_id": asked["comment_id"],
            "answer_text": "Friday",
        }
        self._call("record_question_answer", args)
        with self.assertRaisesRegex(ToolError, "Already answered by testuser"):
            self._call("record_question_answer", args, user=self.user2)

    def test_choice_must_be_an_option_and_an_answer_is_needed(self):
        asked = self._ask()
        base = {"task_id": self.task.task_id, "question_comment_id": asked["comment_id"]}
        with self.assertRaises(ToolError):
            self._call("record_question_answer", {**base, "choice": "Maybe"})
        with self.assertRaises(ToolError):
            self._call("record_question_answer", base)

    def test_someone_who_cannot_open_the_task_cannot_answer_or_be_the_answerer(self):
        asked = self._ask()
        args = {
            "task_id": self.task.task_id,
            "question_comment_id": asked["comment_id"],
            "answer_text": "x",
        }
        with self.assertRaises(ToolError):
            self._call("record_question_answer", args, user=self.outsider)
        with self.assertRaises(ToolError):
            self._call("record_question_answer", {**args, "answered_by": str(self.outsider.id)})
        self.assertFalse(TaskQuestion.objects.get(task=self.task).answered_at)

    def test_a_plain_comment_is_not_a_question(self):
        plain = self._call("add_comment", {"task_id": self.task.task_id, "body_text": "hi"})
        with self.assertRaisesRegex(ToolError, "not a question"):
            self._call(
                "record_question_answer",
                {
                    "task_id": self.task.task_id,
                    "question_comment_id": plain["comment_id"],
                    "answer_text": "x",
                },
            )

    # -- reading ----------------------------------------------------------------------------

    def test_get_task_shows_open_and_recently_answered_questions(self):
        first = self._ask(text="One?")
        self._ask(text="Two?")
        self._call(
            "record_question_answer",
            {
                "task_id": self.task.task_id,
                "question_comment_id": first["comment_id"],
                "answer_text": "ok",
            },
        )
        got = self._call("get_task", {"task_id": self.task.task_id})
        self.assertEqual([q["status"] for q in got["questions"]], ["answered", "open"])
        self.assertEqual(got["questions"][0]["answer"]["text"].count("ok"), 1)
        with override_settings(AGENT_QUESTIONS=False):
            self.assertNotIn("questions", self._call("get_task", {"task_id": self.task.task_id}))

    def test_waiting_comments_lists_the_deciders_open_questions_even_if_replied(self):
        self._ask(user=self.user2)  # asked by user2's agent, decided by the assignee (user)
        TaskComments.objects.create(
            task=self.task, sender=self.user, comment_id=99, comment_body=[]
        )
        got = self._call("list_my_waiting_comments", {})
        self.assertEqual(len(got["questions_for_you"]), 1)
        self.assertEqual(got["questions_for_you"][0]["question"].count("Ship on Friday?"), 1)
        self.assertNotIn(
            "questions_for_you", self._call("list_my_waiting_comments", {}, user=self.user2)
        )

    def test_deleted_question_comment_is_not_open(self):
        asked = self._ask()
        TaskComments.objects.filter(task=self.task, comment_id=asked["comment_id"]).update(
            is_deleted=True
        )
        self.assertNotIn("questions", self._call("get_task", {"task_id": self.task.task_id}))

    def test_queries_do_not_grow_with_the_questions(self):
        def count(fn):
            from django.db import connection
            from django.test.utils import CaptureQueriesContext

            with CaptureQueriesContext(connection) as c:
                fn()
            return len(c)

        self._ask(text="q0")
        read = lambda: self._call("get_task", {"task_id": self.task.task_id})  # noqa: E731
        wait = lambda: self._call("list_my_waiting_comments", {})  # noqa: E731
        read(), wait()
        base_read, base_wait = count(read), count(wait)
        for n in range(4):
            self._ask(text=f"q{n + 1}")
        self.assertLessEqual(count(read), base_read + 2)  # comments list grows by rows, not queries
        self.assertLessEqual(count(wait), base_wait + 1)

    # -- the app's read ---------------------------------------------------------------------

    def _rest(self, user, **params):
        self.authenticate(user)
        return self.client.get(URL, {"team_id": str(self.team.team_id), **params})

    def test_rest_lists_the_callers_open_questions(self):
        asked = self._ask(due_date="2026-12-20")
        body = self._rest(self.user).json()
        self.assertEqual(body["count"], 1)
        row = body["questions"][0]
        self.assertEqual(row["task_id"], self.task.task_id)
        self.assertEqual(row["comment_id"], asked["comment_id"])
        self.assertEqual(row["options"], ["Yes", "No"])
        self.assertEqual(row["due_date"], "2026-12-20")
        self.assertEqual(row["asked_by"]["id"], str(self.user.id))
        self.assertEqual(self._rest(self.user2).json(), {"questions": [], "count": 0})
        # Answered anywhere: it leaves the list.
        self._call(
            "record_question_answer",
            {
                "task_id": self.task.task_id,
                "question_comment_id": asked["comment_id"],
                "answer_text": "ok",
            },
        )
        self.assertEqual(self._rest(self.user).json()["count"], 0)

    def test_rest_needs_a_team_and_is_empty_while_off(self):
        self._ask()
        self.authenticate(self.user)
        self.assertEqual(self.client.get(URL).status_code, 400)
        with override_settings(AGENT_QUESTIONS=False):
            self.assertEqual(self._rest(self.user).json(), {"questions": [], "count": 0})

    # -- which app asked (MIP-3618) ---------------------------------------------------------

    def _ask_from(self, user, via):
        return self._call(
            "add_comment",
            {
                "task_id": self.task.task_id,
                "body_text": "Blocked on a call.",
                "question": {"text": "Ship on Friday?"},
            },
            user=user,
            via=via,
        )

    def test_rest_says_which_of_the_readers_own_apps_asked(self):
        via = {"kind": "oauth", "connection_id": "c1", "client_name": "My client", "app": "claude"}
        self._ask_from(self.user, via)
        [row] = self._rest(self.user).json()["questions"]
        self.assertEqual(row["asked_via"], via)

    def test_rest_gives_only_the_kind_and_app_of_another_members_app(self):
        key = {"kind": "api_key", "key_id": "k1", "key_name": "my-laptop", "key_prefix": "gk_ab"}
        for stored, shown in (
            ({**key, "app": "chatgpt"}, {"kind": "api_key", "app": "chatgpt"}),
            (key, {"kind": "api_key"}),
        ):
            with self.subTest(shown=shown):
                asked = self._ask_from(self.user2, stored)
                res = self._rest(self.user)
                row = next(
                    r for r in res.json()["questions"] if r["comment_id"] == asked["comment_id"]
                )
                self.assertEqual(row["asked_via"], shown)
                self.assertNotIn("my-laptop", res.content.decode())
                self.assertNotIn("gk_ab", res.content.decode())

    def test_rest_names_the_option_the_recommendation_means(self):
        for recommendation, expected in (("Yes: tests are green", "Yes"), ("Wait and see", None)):
            with self.subTest(recommendation=recommendation):
                asked = self._ask(recommendation=recommendation)
                rows = self._rest(self.user).json()["questions"]
                row = next(r for r in rows if r["comment_id"] == asked["comment_id"])
                self.assertEqual(row["recommended_option"], expected)

    def test_rest_says_nothing_when_the_app_is_not_known(self):
        asked = self._ask()
        TaskQuestion.objects.filter(comment_id=asked["comment_id"]).update(ask_via=None)
        [row] = self._rest(self.user).json()["questions"]
        self.assertIsNone(row["asked_via"])

    def test_rest_says_which_app_asked_on_answered_and_closed_rows_too(self):
        via = {"kind": "oauth", "app": "claude"}
        answered = self._ask_from(self.user2, via)
        self._answer(answered)
        closed = self._ask_from(self.user2, via)
        self._set_status(self.task, "Closed")
        rows = self._rest(self.user, include_answered="1").json()["answered"]
        self.assertEqual(
            {r["comment_id"]: r["asked_via"] for r in rows},
            {answered["comment_id"]: via, closed["comment_id"]: via},
        )

    # -- closed with the task (MIP-3348) ----------------------------------------------------

    def _set_status(self, task, status):
        TaskMaster.objects.filter(pk=task.pk).update(status=status)

    def _answer(self, asked, text="ok"):
        return self._call(
            "record_question_answer",
            {
                "task_id": self.task.task_id,
                "question_comment_id": asked["comment_id"],
                "answer_text": text,
            },
        )

    def test_a_question_closes_with_its_task_and_comes_back_when_it_reopens(self):
        asked = self._ask()
        self._set_status(self.task, "Closed")
        body = self._rest(self.user, include_answered="1").json()
        self.assertEqual((body["count"], body["questions"]), (0, []))
        [row] = body["answered"]
        self.assertTrue(row["closed_with_task"])
        self.assertIsNone(row["answer"])
        self.assertEqual(row["comment_id"], asked["comment_id"])
        self.assertTrue(row["closed_at"])
        # Agents see it in get_task and it is not in the waiting list.
        [q] = self._call("get_task", {"task_id": self.task.task_id})["questions"]
        self.assertEqual(q["status"], "closed_with_task")
        self.assertNotIn("questions_for_you", self._call("list_my_waiting_comments", {}))
        # Nothing was rewritten: reopening brings it back.
        self._set_status(self.task, "WIP")
        body = self._rest(self.user, include_answered="1").json()
        self.assertEqual(body["count"], 1)
        self.assertEqual(body["answered"], [])
        [q] = self._call("get_task", {"task_id": self.task.task_id})["questions"]
        self.assertEqual(q["status"], "open")
        self.assertTrue(TaskQuestion.objects.filter(comment_id=asked["comment_id"]).exists())

    def test_rejected_and_a_closed_parent_or_milestone_close_it_too(self):
        parent = TaskMaster.objects.create(
            team=self.team, project=self.project, reporter=self.user, title="Parent", status="WIP"
        )
        TaskMaster.objects.filter(pk=self.task.pk).update(parent_task_id=parent.task_id)
        self._ask()
        self.assertEqual(self._rest(self.user).json()["count"], 1)
        self._set_status(self.task, "Rejected")
        self.assertEqual(self._rest(self.user).json()["count"], 0)
        self._set_status(self.task, "WIP")
        self._set_status(parent, "Closed")
        body = self._rest(self.user, include_answered="1").json()
        self.assertEqual(body["count"], 0)
        self.assertEqual(len(body["answered"]), 1)
        self._set_status(parent, "WIP")
        self.assertEqual(self._rest(self.user).json()["count"], 1)

    def test_an_answer_is_still_accepted_on_a_closed_question_and_closes_it_normally(self):
        asked = self._ask()
        self._set_status(self.task, "Closed")
        self._answer(asked, "Friday")
        body = self._rest(self.user, include_answered="1").json()
        [row] = body["answered"]
        self.assertNotIn("closed_with_task", row)
        self.assertEqual(row["answer"]["text"], "Friday")
        self.assertEqual(body["count"], 0)

    def test_old_closed_questions_leave_the_quiet_list_and_the_task_status_is_not_written(self):
        self._ask()
        self._set_status(self.task, "Closed")
        TaskMaster.objects.filter(pk=self.task.pk).update(
            ts_updated_at=timezone.now() - timedelta(days=20)
        )
        body = self._rest(self.user, include_answered="1").json()
        self.assertEqual((body["count"], body["answered"]), (0, []))
        self.assertEqual(TaskMaster.objects.get(pk=self.task.pk).status, "Closed")

    def test_closed_check_costs_the_same_queries_for_many_tasks(self):
        from django.db import connection
        from django.test.utils import CaptureQueriesContext

        def count():
            with CaptureQueriesContext(connection) as c:
                self._rest(self.user, include_answered="1")
            return len(c)

        self._ask()
        count()
        base = count()
        for n in range(4):
            other = TaskMaster.objects.create(
                team=self.team,
                project=self.project,
                reporter=self.user2,
                assignee=self.user,
                title=f"T{n}",
                status="Closed" if n % 2 else "WIP",
            )
            self._call(
                "add_comment",
                {
                    "task_id": other.task_id,
                    "body_text": "q",
                    "question": {"text": "Go?", "options": ["Yes"]},
                },
            )
        self.assertLessEqual(count(), base + 2)


class RecommendedOptionTests(SimpleTestCase):
    def test_named_by_its_words_or_its_number(self):
        for recommendation, expected in (
            ("March: the review ends in February.", "March"),
            ("march", "March"),
            ("March 15, the review ends first", "March 15"),
            ("April - March leaves no room", "April"),
            ("Option 2, it is safer", "April"),
            ("April（レビューが先）", "April"),
        ):
            with self.subTest(recommendation):
                self.assertEqual(
                    recommended_option(["March", "April", "March 15"], recommendation), expected
                )

    def test_nothing_is_claimed_when_it_is_not_certain(self):
        for recommendation in ("", "March is too early", "I would not pick March", "Option 9"):
            with self.subTest(recommendation):
                self.assertIsNone(recommended_option(["March", "April"], recommendation))

    def test_named_by_the_first_words_of_an_option(self):
        """The shapes real questions take: the option says more than the recommendation repeats."""
        merge = ["Yes, merge both when green", "Change something first"]
        minutes = ["Yes, accept about 53 minutes and close", "Pay for larger machines"]
        labelled = ["A: a button on every tab", "B: a fifth tab", "C: leave it"]
        bracketed = ["(a) Read only", "(b) A panel"]
        film = ["Yes, merge both", "Yes, but change something", "No, keep the old film"]
        for options, recommendation, expected in (
            (merge, "Yes: the last two new people stopped there.", merge[0]),
            (merge, "yes. It is safe to undo.", merge[0]),
            (minutes, "Accept about 53 minutes: no picture is dropped.", minutes[0]),
            (labelled, "A: the smallest change.", labelled[0]),
            (labelled, "B. It is what you asked for.", labelled[1]),
            (bracketed, "(a), read only: they can already open it.", bracketed[0]),
            (film, "Yes: it tells one story.", film[0]),
            (["Keep it while both share a team", "End it on their side"], "Keep it. They can.", 0),
            (["はい、公開する", "いいえ"], "はい。直せます。", "はい、公開する"),
        ):
            with self.subTest(recommendation=recommendation, options=options):
                expected = options[expected] if isinstance(expected, int) else expected
                self.assertEqual(recommended_option(options, recommendation), expected)

    def test_the_first_words_claim_nothing_when_they_could_mean_more(self):
        yes_twice = ["Yes, merge, switch stays off", "Yes, merge, then switch it on", "Not yet"]
        for options, recommendation in (
            (yes_twice, "Yes, merge and then switch it on."),
            (
                ["Yes, as written", "Yes, with my changes"],
                "Yes, with your reading of the Japanese.",
            ),
            (["Yes, merge it", "No, not now"], "Yes, but only after the next release."),
            (["No, merge it later", "Wait a week"], "Merge it: nothing waits for it."),
            (["A new button on the page", "Leave it"], "A. It is the smallest."),
            (["Version 1.5 only", "Version 2"], "Version 1: it is done."),
            (["Yes, merge it", "No"], "Yesterday's run passed."),
            (["Yes, merge both", "Merge only the first"], "Yes, merge only the first."),
            (["Merge now", "Wait a week"], "Merge, later this week."),
            (["Merge now", "Wait a week"], "Merge: not yet."),
            (["Yes, merge it now", "Wait"], "Yes... but not now."),
            (["A: button", "B: tab"], "A, B: do both."),
            (["A: button", "B: tab"], "A: no. B is better."),
            (["(a) Read only", "(b) A panel"], "(a) and (b): do both."),
            (["(a) Read only", "(b) A panel"], "(a) is too weak; take (b)."),
            (["No limit", "100 a day"], "No: set a limit."),
            (["1.5 hours", "3 hours"], "1: it is enough."),
            (["Yes, as it is, with edits", "No"], "Yes: as it is."),
            (["はい、今すぐ公開する", "来週にする"], "はい、来週にする。"),
            (["はい、公開する", "いいえ"], "はい。でも直してから。"),
            (["A: button", "B: tab"], "A. Not enough; take B."),
            (["Yes, merge all", "No"], "Yes: all except the last."),
            (["Yes, publish today", "Wait for counsel"], "Yes: wait for counsel."),
            (["Yes, merge it now", "No"], "Yes: merge next week."),
            (["Yes, delete the data", "No"], "Yes - for the second one only."),
        ):
            with self.subTest(recommendation=recommendation, options=options):
                self.assertIsNone(recommended_option(options, recommendation))
