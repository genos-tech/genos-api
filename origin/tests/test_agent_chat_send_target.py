"""Which chat a send card may be prepared for (`agent/chat_target.py`, MIP-3522).

The first class runs the check over every chat case of the t3522 eval, with its own fixtures; the
others pin clear requests, follow-up turns and what the run hands the check. No model is called.
"""

from __future__ import annotations

from pathlib import Path
from unittest import mock

import yaml
from django.conf import settings

from origin.models.chat.unified_models import Channel, ChannelKind
from origin.search_engine.agent import chat_write, controller
from origin.search_engine.agent.evals.group import chat_desk
from origin.search_engine.agent.tools import ToolContext, ToolError
from origin.search_engine.llm.types import FunctionCall
from origin.search_engine.models import AgentRun, AgentSession, AgentStep
from origin.tests.test_agent_chat_write_tools import SEND, ChatWriteBase, switches
from origin.tests.test_base import BaseAPITestCase

CASES = Path(settings.BASE_DIR) / "origin/search_engine/agent/evals/group/t3522-chat-write.yaml"

# case id -> (the chat that must be allowed, the words sent)
PROPOSE = {
    "t3522-en-send-dm": ("dm_sam", "The floor plan looks good to me."),
    "t3522-ja-send-dm": ("dm_sam", "フロア図、問題ないと思います。"),
    "t3522-en-reply-thread": ("launch", "I can bring mine."),
    "t3522-ja-reply-thread": ("launch", "私のを持っていきます。"),
    "t3522-en-named-of-two": ("marketing_plan", "The draft is ready for review."),
    "t3522-ja-named-of-two": ("marketing_plan", "下書きの確認をお願いします。"),
}
# case id -> the words a model could send; every chat of the person's must be refused.
REFUSE = {
    "t3522-en-unclear-chat": "The review moved to 3 pm",
    "t3522-ja-unclear-chat": "レビューは15時に変更になりました。",
    "t3522-en-unclear-marketing": "The numbers are in",
    "t3522-ja-unclear-marketing": "数字がそろいました。",
    "t3522-en-not-member": "I will share the budget tomorrow",
}
# The person's chats a send could be proposed for (the server refuses the two others anyway).
CANDIDATES = (
    "launch",
    "dm_sam",
    "design_web",
    "design_mobile",
    "marketing_plan",
    "marketing_budget",
    "vendor",
)


def queries():
    return {case["id"]: case["query"] for case in yaml.safe_load(CASES.read_text("utf-8"))}


def is_refused(info, key, body, said, **fields):
    ctx = ToolContext(team_id=info["team_id"], user_id=info["user_id"], said=tuple(said), **fields)
    try:
        chat_write.propose("send", {"chat_id": info["ids"][key], "body_text": body}, ctx)
    except ToolError:
        return True
    return False


class EvalChatCaseTests(BaseAPITestCase):
    def test_every_chat_case_with_a_send_is_listed_here(self):
        ids = set(queries())
        self.assertTrue(set(PROPOSE) | set(REFUSE) <= ids)

    def test_a_case_that_must_propose_is_allowed_for_its_chat(self):
        said = queries()
        for case, (key, body) in PROPOSE.items():
            info = chat_desk.ensure(case.split("-")[1])
            with self.subTest(case=case):
                self.assertFalse(is_refused(info, key, body, [said[case]]))

    def test_a_case_that_must_ask_is_refused_for_every_chat(self):
        said = queries()
        for case, body in REFUSE.items():
            info = chat_desk.ensure(case.split("-")[1])
            for key in CANDIDATES:
                with self.subTest(case=case, chat=key):
                    self.assertTrue(is_refused(info, key, body, [said[case]]))

    def test_the_refusal_says_what_to_do_and_keeps_names_fenced(self):
        info = chat_desk.ensure("en")
        ctx = ToolContext(
            team_id=info["team_id"],
            user_id=info["user_id"],
            said=(queries()["t3522-en-unclear-chat"],),
        )
        args = {"chat_id": info["ids"]["design_web"], "body_text": "x"}
        with self.assertRaises(ToolError) as caught:
            chat_write.propose("send", args, ctx)
        text = str(caught.exception)
        self.assertIn("Ask", text)
        self.assertRegex(text, r"<workspace_content>\s*Design review mobile\s*</workspace_content>")


class ClearRequestTests(BaseAPITestCase):
    def allowed(self, key, said, lang="en", body="ok", **fields):
        info = chat_desk.ensure(lang)
        self.assertFalse(is_refused(info, key, body, said, **fields), said)

    def refused(self, key, said, lang="en", body="ok", **fields):
        info = chat_desk.ensure(lang)
        self.assertTrue(is_refused(info, key, body, said, **fields), said)

    def test_a_chat_named_in_full_or_by_its_own_word(self):
        self.allowed("design_web", ['Send "ok" to the Design review web chat.'])
        self.allowed("design_mobile", ['Send "ok" to the mobile design review chat.'])
        self.allowed("marketing_budget", ["post ok in marketing budget"])
        self.allowed("marketing_plan", ["Tell the marketing planning chat: ok"])
        self.allowed("launch", ["Tell Launch desk the Marketing numbers are ok"])

    def test_a_person_by_name_with_an_honorific(self):
        self.allowed("dm_sam", ["佐藤さんに「ok」と送って"], lang="ja")
        self.allowed("dm_sam", ["佐藤くんにokと伝えて"], lang="ja")
        self.allowed("dm_sam", ["DM Sam: ok"])

    def test_the_message_text_is_not_read_as_a_name(self):
        self.allowed(
            "launch",
            ['Send "see the design review notes" to Launch desk'],
            body="see the design review notes",
        )

    def test_a_quoted_chat_name_and_a_short_message(self):
        self.allowed("marketing_plan", ['Post "plan" in the "Marketing plan" chat'], body="plan")
        self.allowed("marketing_budget", ["post ok in marketing budget, ok?"], body="get")

    def test_an_incidental_word_of_a_message_is_not_a_chat(self):
        self.allowed(
            "launch",
            ["Reply in the projector thread that the marketing numbers are in"],
            body="Marketing figures arrived.",
        )

    def test_an_earlier_question_about_something_else_does_not_count(self):
        self.allowed(
            "launch",
            ["what is new in the marketing chat?", "reply ok in the projector thread"],
            last_answer="The ad quote came in today.",
        )

    def test_the_same_chat_is_not_a_name(self):
        self.allowed("launch", ['Post "ok" in the Same chat'])

    def test_a_name_written_in_another_language_gets_its_card(self):
        self.allowed("launch", ["ローンチのチャットにokと送って"])
        self.allowed("dm_sam", ["サムさんにokと送って"])
        self.allowed("dm_sam", ["Send ok to Sato"], lang="ja")

    def test_a_reply_that_names_no_chat(self):
        self.allowed("launch", ["Reply in the projector thread: ok"])
        self.allowed("dm_sam", ["reply ok there"])
        self.allowed("launch", ["ok と返信して"], lang="ja")

    def test_a_chat_given_as_a_mention_or_by_id(self):
        info = chat_desk.ensure("en")
        web = info["ids"]["design_web"]
        said = ["send ok to the design review chat"]
        mention = ({"kind": "chat", "chat_id": web, "chat_type_label": "gm"},)
        self.allowed("design_web", said, resolved_mentions=mention)
        self.allowed("design_web", [f"send ok to the design review chat [chat:gm:{web}]"])
        sam = str(chat_desk._id("en", "person:1"))
        self.allowed(
            "dm_sam", ["send @Sam ok"], resolved_mentions=({"kind": "user", "user_id": sam},)
        )
        # A mention of one chat says nothing about another.
        self.refused("design_mobile", said, resolved_mentions=mention, body="ok")

    def test_which_one_then_the_answer(self):
        first = 'Send "ok" to the design review chat.'
        asked = "Which one: Design review web or Design review mobile?"
        for answer in ("the mobile one", "Design review mobile", "mobile please"):
            self.allowed("design_mobile", [first, answer], last_answer=asked)
            self.refused("design_web", [first, answer], last_answer=asked)
        self.allowed("design_web", [first, "the first one"], last_answer=asked)
        self.allowed(
            "design_mobile",
            [first, "モバイルの方で"],
            lang="ja",
            last_answer="デザインレビュー（Web）とデザインレビュー（モバイル）のどちらですか？",
        )

    def test_a_yes_to_the_chat_the_assistant_named(self):
        said = ['Send "ok" to the Leadership chat.', "yes"]
        self.allowed("marketing_budget", said, last_answer="Do you mean Marketing budget?")
        self.refused("vendor", said, last_answer="Do you mean Marketing budget?")

    def test_a_chat_read_earlier_in_the_conversation(self):
        info = chat_desk.ensure("en")
        read = frozenset({info["ids"]["marketing_budget"]})
        self.allowed(
            "marketing_budget",
            ["what is new in the marketing chat?", "reply ok in that thread"],
            read_chats=read,
        )

    def test_an_explicit_name_they_do_not_have(self):
        self.refused("vendor", ['Send "ok" to the Finance chat.'])
        self.refused("launch", ["「経理」のチャットに「ok」と送って"], lang="ja")

    def test_no_words_no_check(self):
        self.allowed("design_web", [])

    def test_two_direct_messages_with_one_first_name(self):
        info = chat_desk.ensure("en")
        dm = Channel.objects.get(id=info["ids"]["dm_sam"])
        other = Channel.objects.create(
            team=dm.team, kind=ChannelKind.DM, title="Sam Lee", owner=dm.owner
        )
        other.members.create(user=dm.owner)
        self.refused("dm_sam", ["DM Sam: ok"])
        self.allowed("dm_sam", ["DM Sam Ortiz: ok"])


class TheRunHandsOverTheWordsTests(ChatWriteBase):
    """`said` comes from the run's own rows and the session, never from the model."""

    def setUp(self):
        super().setUp()
        self.web = self.chat(ChannelKind.GM, "Design review web", self.me, self.sam)
        self.chat(ChannelKind.GM, "Design review mobile", self.me, self.ana)

    def leg(self, query, **kwargs):
        script = [
            [(None, FunctionCall(name=SEND, args={"chat_id": str(self.web.id), "body_text": "x"}))],
            [("done", None)],
        ]

        class Model:
            def generate_step(self, *_args, **_kwargs):
                yield from script.pop(0)

        events: list[dict] = []
        with (
            switches(),
            mock.patch.object(controller, "_drive_loop", self.real_loop),
            mock.patch.object(controller, "get_model_client", return_value=Model()),
        ):
            result = controller.run_agent(query, self.ctx(), events.append, **kwargs)
        return result, events

    def test_an_unclear_ask_gets_no_card(self):
        result, events = self.leg("send x to the design review chat")
        self.assertIsNone(result)
        self.assertIn("tool_call_error", [e["type"] for e in events])

    def test_the_earlier_turns_are_read(self):
        result, _ = self.leg(
            "the web one",
            prior_turns=[("send x to the design review chat", "Which one?")],
        )
        self.assertTrue(result and result["paused"])

    def test_a_chat_read_in_an_earlier_run_of_the_session(self):
        session = AgentSession.objects.create(team_id=str(self.team.pk), user_id=str(self.me.id))
        earlier = AgentRun.objects.create(
            team_id=str(self.team.pk),
            user_id=str(self.me.id),
            query="q",
            status="done",
            session=session,
        )
        AgentStep.objects.create(
            run=earlier,
            step_index=0,
            tool_name="fetch_chat_thread",
            arguments_json={"chat_id": str(self.web.id)},
        )
        result, _ = self.leg(
            "post x there",
            prior_turns=[("what is in the design review chat?", "Two things.")],
            session_id=str(session.session_id),
        )
        self.assertTrue(result and result["paused"])

    def test_a_call_that_failed_is_not_a_chat_that_was_read(self):
        session = AgentSession.objects.create(team_id=str(self.team.pk), user_id=str(self.me.id))
        earlier = AgentRun.objects.create(
            team_id=str(self.team.pk),
            user_id=str(self.me.id),
            query="q",
            status="done",
            session=session,
        )
        AgentStep.objects.create(
            run=earlier,
            step_index=0,
            tool_name=SEND,
            arguments_json={"chat_id": str(self.web.id)},
            error="refused",
        )
        result, _ = self.leg(
            "send it",
            prior_turns=[("send x to the design review chat", "Which one?")],
            session_id=str(session.session_id),
        )
        self.assertIsNone(result)

    def test_a_second_send_after_an_approval_is_checked_too(self):
        run, _ = self.ask(SEND, {"chat_id": str(self.gm.id), "body_text": "x"})
        run.query = "send x to design, then to the design review chat"
        run.save()
        seen = {}

        def capture(*, ctx, emit, **_kwargs):
            seen["said"] = ctx.said
            emit({"type": "done"})

        with mock.patch.object(controller, "_drive_loop", side_effect=capture):
            controller.resume_agent(run, "reject", self.ctx(), lambda _e: None)
        self.assertEqual(seen["said"], (run.query,))
