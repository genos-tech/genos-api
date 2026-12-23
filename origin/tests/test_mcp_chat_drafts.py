"""A connected app can save a chat draft over MCP, and nothing else (MIP-3520).

`create_chat_draft` stores the message with `chat_drafts.save_draft`: nothing is posted, notified
or indexed, and the person sends it themselves. It exists only while `CHAT_DRAFTS_ENABLED` is on,
is part of the write permission, and asks the same "may you post here?" checks as a send. Genos's
own assistant does not have it and does not read drafts.
"""

from __future__ import annotations

import re
import uuid
from datetime import timedelta
from pathlib import Path

from django.conf import settings
from django.test import override_settings
from django.utils import timezone
from oauth2_provider.models import AccessToken, Application

from origin.models.chat.draft_models import ChatDraft
from origin.models.chat.unified_models import (
    Activity,
    Channel,
    ChannelKind,
    ChannelMember,
    Message,
)
from origin.models.common.api_key_models import SCOPE_READ, SCOPE_WRITE, ApiKey
from origin.models.common.mcp_connection_models import McpConnection
from origin.models.common.mention_group_models import MentionGroupMaster
from origin.models.common.team_models import TeamMaster, TeamMembers
from origin.models.project.prj_models import ProjectMaster, ProjectMembers
from origin.search_engine.agent.tools import (
    MCP_ONLY_REGISTRY,
    REGISTRY,
    get_app_tool,
)
from origin.services.archive import archive_group_chat, archive_project
from origin.services.member_roles import EDITOR, VIEWER
from origin.tests.cross_team_fixtures import CrossTeamTestCase
from origin.tests.test_mcp_endpoint import MCP, McpBase
from origin.tests.test_mcp_oauth_foundation import CALLBACK, RESOURCE, oauth_on
from origin.views.public.mcp import surfaces, tools

TOOL = "create_chat_draft"


@override_settings(CHAT_DRAFTS_ENABLED=True)
class DraftToolBase(McpBase):
    def setUp(self):
        super().setUp()
        self.gm = self.chat("Design crew", self.user, self.user2)
        self._key(scope=SCOPE_WRITE)
        self.key = ApiKey.objects.get(user=self.user)

    def chat(self, title, *members, kind=ChannelKind.GM, team=None):
        channel = Channel.objects.create(
            team=team or self.team, kind=kind, title=title, owner=members[0]
        )
        for user in members:
            ChannelMember.objects.create(channel=channel, user=user, role="member")
        return channel

    def message(self, channel, *, reply_to=None):
        seq = Message.objects.filter(channel=channel).count() + 1
        return Message.objects.create(
            channel=channel,
            sender=self.user2,
            seq=seq,
            body=[{"type": "paragraph", "content": [{"type": "text", "text": "root"}]}],
            body_text="root",
            is_thread_reply=reply_to is not None,
            thread_root=reply_to,
            parent=reply_to,
        )

    def draft(self, body_text="Yes, before 3 pm.", chat=None, **arguments):
        arguments = {"chat_id": str((chat or self.gm).id), "body_text": body_text, **arguments}
        result = self._result(self._call(TOOL, arguments))
        return result, result["content"][0]["text"]

    def saved(self, *args, **kwargs):
        result, text = self.draft(*args, **kwargs)
        self.assertFalse(result["isError"], text)
        return result["structuredContent"]

    def refused(self, *args, **kwargs):
        result, text = self.draft(*args, **kwargs)
        self.assertTrue(result["isError"], text)
        self.assertFalse(ChatDraft.objects.exists(), "a refused call stores nothing")
        return text

    def listed(self, **kwargs):
        return {t["name"]: t for t in self._result(self._rpc("tools/list", **kwargs))["tools"]}


class TestTheSwitchAndThePermission(DraftToolBase):
    def test_a_write_key_sees_it_on_the_full_and_core_endpoints(self):
        self.assertIn(TOOL, self.listed())
        self.assertTrue(surfaces.publishes(surfaces.CORE, TOOL))

    def test_the_switch_off_hides_it_and_refuses_the_call(self):
        with override_settings(CHAT_DRAFTS_ENABLED=False):
            self.assertNotIn(TOOL, self.listed())
            response = self._call(TOOL, {"chat_id": str(self.gm.id), "body_text": "hi"})
            self.assertIn("Unknown tool", response.data["error"]["message"])
        self.assertFalse(ChatDraft.objects.exists())

    def test_a_read_key_neither_sees_it_nor_may_call_it(self):
        self._key(scope=SCOPE_READ)
        self.assertNotIn(TOOL, self.listed())
        self.assertIn("read", self.refused().lower())

    def test_it_needs_no_opt_in_for_deleting(self):
        tool = tools.BY_NAME[TOOL]
        self.assertTrue(tool.write)
        self.assertFalse(tool.destructive)


class TestSavingADraft(DraftToolBase):
    def test_the_answer_and_the_stored_row(self):
        answer = self.saved()

        row = ChatDraft.objects.get()
        self.assertEqual((row.user_id, row.channel_id), (self.user.id, self.gm.id))
        self.assertIsNone(row.thread_root_id)
        self.assertEqual(row.body_text, "Yes, before 3 pm.")
        self.assertEqual(row.api_key_id, self.key.id)
        self.assertIsNone(row.mcp_connection_id)
        self.assertEqual(answer["status"], "draft_saved_not_sent")
        self.assertEqual(answer["chat_name"], "Design crew")
        self.assertEqual(answer["other_people_who_would_see_it"], 1)
        self.assertEqual(
            answer["chat_url"],
            f"{settings.FRONTEND_BASE_URL.rstrip('/')}/workspace/chat/gm/{self.gm.id}",
        )
        self.assertEqual(answer["expires_at"], row.expires_at.isoformat())
        self.assertAlmostEqual(
            row.expires_at, timezone.now() + timedelta(days=7), delta=timedelta(minutes=1)
        )
        self.assertFalse(answer["replaced_an_older_draft"])

    def test_nothing_is_posted_or_notified(self):
        self.saved(f"Hi [@other](user:{self.user2.id})")
        self.assertFalse(Message.objects.exists())
        self.assertFalse(Activity.objects.exists())

    def test_the_answer_says_nothing_about_sending_later(self):
        _, text = self.draft()
        self.assertIn("Nothing was sent", text)

    def test_a_newer_draft_replaces_the_older(self):
        self.saved("one")
        self.assertTrue(self.saved("two")["replaced_an_older_draft"])
        self.assertEqual(ChatDraft.objects.get().body_text, "two")

    def test_a_thread_has_its_own_draft(self):
        root = self.message(self.gm)
        self.saved("in the chat")
        answer = self.saved("in the thread", thread_id=str(root.id))
        self.assertFalse(answer["replaced_an_older_draft"])
        self.assertTrue(answer["chat_url"].endswith(f"/{self.gm.id}/thread/{root.id}"))
        self.assertEqual(
            ChatDraft.objects.filter(thread_root=root).get().body_text, "in the thread"
        )

    def test_a_pasted_chat_or_thread_link_names_the_place(self):
        root = self.message(self.gm)
        url = f"https://genosai.dev/workspace/chat/gm/{self.gm.id}/thread/{root.id}"
        result = self._result(self._call(TOOL, {"chat_id": url, "body_text": "x"}))
        self.assertFalse(result["isError"], result)
        self.assertEqual(ChatDraft.objects.get().thread_root_id, root.id)

    def test_a_person_is_mentioned_and_lists_and_links_are_kept(self):
        self.saved(
            f"Hi [@other](user:{self.user2.id})\n\n- one\n- two\n\n"
            "1. first\n\nSee https://example.com/a"
        )
        body = ChatDraft.objects.get().body
        self.assertEqual(
            [b["type"] for b in body],
            ["paragraph", "bulletListItem", "bulletListItem", "numberedListItem", "paragraph"],
        )
        mention = next(n for n in body[0]["content"] if n["type"] == "mention")
        self.assertEqual(mention["props"]["userId"], str(self.user2.id))

    def test_a_link_shows_its_full_address(self):
        self.saved("Read [the plan](https://example.com/plan) today")
        row = ChatDraft.objects.get()
        link = next(n for n in row.body[0]["content"] if n["type"] == "link")
        self.assertEqual(link["href"], "https://example.com/plan")
        self.assertEqual(link["content"][0]["text"], "https://example.com/plan")
        shown = "".join(
            n["text"] if n["type"] == "text" else n["content"][0]["text"]
            for n in row.body[0]["content"]
        )
        self.assertEqual(shown, "Read the plan (https://example.com/plan) today")

    def test_an_app_connection_is_recorded_with_its_app(self):
        with oauth_on():
            app = Application.objects.create(
                client_id="claude-test",
                client_type=Application.CLIENT_PUBLIC,
                authorization_grant_type=Application.GRANT_AUTHORIZATION_CODE,
                redirect_uris=CALLBACK,
                name="Claude",
            )
            connection = McpConnection.objects.create(
                user=self.user,
                application=app,
                default_team=self.team,
                team_ids=[str(self.team.team_id)],
                scope="write",
            )
            AccessToken.objects.create(
                user=self.user,
                application=app,
                token="t" * 30,
                scope="mcp:read mcp:write",
                expires=timezone.now() + timedelta(hours=1),
                resource=[RESOURCE],
            )
            self.client.credentials(HTTP_AUTHORIZATION=f"Bearer {'t' * 30}")
            self.saved()
        row = ChatDraft.objects.get()
        self.assertEqual((row.mcp_connection_id, row.app), (connection.id, "claude"))
        self.assertIsNone(row.api_key_id)


class TestWhereADraftMayBeMade(DraftToolBase):
    """The send function's own rules (`chat_messages.writable_chat`), and the key's team."""

    def test_a_chat_the_person_is_not_in(self):
        other = self.chat("Secret", self.user2)
        self.assertIn("not found", self.refused(chat=other))

    def test_a_chat_that_does_not_exist_reads_the_same(self):
        other = self.chat("Secret", self.user2)
        missing = Channel(id=uuid.uuid4())
        self.assertEqual(
            self.refused(chat=other).replace(str(other.id), "X"),
            self.refused(chat=missing).replace(str(missing.id), "X"),
        )

    def test_a_chat_of_another_team(self):
        team = TeamMaster.objects.create(team_name="Elsewhere", owner=self.user)
        TeamMembers.objects.create(team=team, attendee=self.user)
        other = self.chat("Theirs", self.user, team=team)
        self.assertIn("not found", self.refused(chat=other))

    def test_an_archived_chat(self):
        archive_group_chat(self.gm)
        self.assertIn("archived", self.refused())

    def test_an_archived_project_chat(self):
        project = ProjectMaster.objects.create(
            team=self.team, project_name="Apollo", owner=self.user
        )
        ProjectMembers.objects.create(project=project, attendee=self.user)
        ProjectMembers.objects.create(project=project, attendee=self.user2)
        chat = Channel.objects.get(project=project, kind=ChannelKind.PM)
        answer = self.saved(chat=chat)
        self.assertEqual(answer["other_people_who_would_see_it"], 1)
        ChatDraft.objects.all().delete()
        archive_project(project)
        self.assertIn("archived", self.refused(chat=chat))

    def test_a_thread_of_another_chat(self):
        other = self.chat("Other", self.user)
        root = self.message(other)
        self.assertIn("Thread not found", self.refused(thread_id=str(root.id)))


@override_settings(CHAT_DRAFTS_ENABLED=True)
class TestAChatSharedFromAnotherTeam(CrossTeamTestCase, McpBase):
    def draft_as_guest(self, role_ceiling):
        channel, _ = self.shared_chat(role_ceiling=role_ceiling)
        ChannelMember.objects.get_or_create(channel=channel, user=self.b_editor)
        self._key(team=self.team_b, user=self.b_editor)
        arguments = {"chat_id": str(channel.id), "body_text": "hello"}
        return self._tool_text(self._call(TOOL, arguments, url=MCP))

    def test_a_guest_who_may_post_can_draft(self):
        text, is_error = self.draft_as_guest(EDITOR)
        self.assertFalse(is_error, text)
        self.assertTrue(ChatDraft.objects.exists())

    def test_a_guest_who_may_only_read_cannot(self):
        text, is_error = self.draft_as_guest(VIEWER)
        self.assertTrue(is_error, text)
        self.assertFalse(ChatDraft.objects.exists())


class TestWhatADraftMayHold(DraftToolBase):
    def test_a_group_mention(self):
        group = MentionGroupMaster.objects.create(
            team=self.team, group_name="design", created_by=self.user
        )
        text = self.refused(f"Hi [@design](group:{group.group_id})")
        self.assertIn("group", text.lower())
        self.assertIn("people", text.lower())

    def test_an_image(self):
        self.assertIn("image", self.refused("![cat](https://example.com/cat.png)").lower())

    def test_an_image_written_as_code_is_text(self):
        self.saved("Write `![alt](url)` to embed")

    def test_blocks_a_draft_does_not_hold(self):
        for markdown in (
            "# Title",
            "> quoted",
            "```\ncode\n```",
            "| a | b |\n| - | - |\n| 1 | 2 |",
            "---",
            "- item\n\n  # not a heading\n\n# Heading",
            "$$\nx^2\n$$",
            "```mermaid\ngraph TD\n```",
        ):
            with self.subTest(markdown):
                self.assertIn("lists", self.refused(markdown))

    def test_a_formula_in_a_line(self):
        self.refused("The area is $x^2$ here")

    def test_a_reference_to_an_item(self):
        for markdown in ("[#MIP-1](task:1)", "[the plan](task:1)", "[task:1]", "[x](/media/a.pdf)"):
            with self.subTest(markdown):
                self.assertIn("address", self.refused(markdown))

    def test_a_bare_display_id_stays_text(self):
        self.saved("See #ZZZ-9")
        self.assertEqual(ChatDraft.objects.get().body_text, "See #ZZZ-9")

    def test_a_person_who_cannot_be_found(self):
        self.assertIn("get_team_members", self.refused(f"[@Nobody](user:{uuid.uuid4()})"))

    def test_an_address_with_hidden_characters(self):
        self.assertIn("address", self.refused("[x](https://example.com/\u202egnp.exe)"))

    def test_an_empty_message(self):
        self.assertIn("body_text", self.refused("  \n "))

    def test_an_argument_that_would_attach_something(self):
        self.refused(attachments=["a.png"])


class TestNobodySendsOrReadsThroughTheAssistant(DraftToolBase):
    """Pins: connected apps get no send, edit or delete; Genos's assistant has no draft tool."""

    def test_the_only_chat_write_published_is_the_draft(self):
        word = re.compile(r"chat|message|channel|thread|mention|dm\b", re.I)
        self.assertEqual([t.name for t in tools.CATALOG if t.write and word.search(t.name)], [TOOL])

    def test_no_tool_calls_the_send_edit_or_delete_functions(self):
        root = Path(settings.BASE_DIR) / "origin"
        call = re.compile(r"\b(send_message|edit_message|delete_message)\b")
        found = [
            str(path.relative_to(root))
            for base in ("views/public", "search_engine/agent/tools")
            for path in (root / base).rglob("*.py")
            if call.search(path.read_text())
        ]
        self.assertEqual(found, [])

    def test_the_assistant_does_not_have_the_tool(self):
        self.assertIn(TOOL, MCP_ONLY_REGISTRY)
        self.assertNotIn(TOOL, REGISTRY)
        self.assertIsNone(get_app_tool(TOOL))

    def test_nothing_of_the_assistant_or_search_reads_drafts(self):
        root = Path(settings.BASE_DIR) / "origin" / "search_engine"
        reads = re.compile(r"ChatDraft|chat_drafts|draft_models")
        found = [str(p) for p in root.rglob("*.py") if reads.search(p.read_text())]
        self.assertEqual(found, [])

    def test_the_chat_reads_do_not_return_a_draft(self):
        self.saved("a-very-private-sentence")
        for name, arguments in (
            ("list_my_chats", {}),
            ("get_chat_thread", {"chat_id": str(self.gm.id)}),
        ):
            result = self._result(self._call(name, arguments))
            self.assertNotIn("a-very-private-sentence", result["content"][0]["text"], name)
