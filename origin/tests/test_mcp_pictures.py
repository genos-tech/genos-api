"""`get_pictures`: an AI app sees the pictures of a task, a comment or a note (MIP-4212).

What is pinned:

- the pictures come as MCP image content, made small and without the upload's metadata, and the
  answer has no `structuredContent` (a client has dropped the images when it had);
- `get_task` and `get_note` say there are pictures, and only when there are;
- the caller gets what the text holds and nothing else: a body can hold any address, and one the
  person or the connection's team may not open is not sent; an outside address is never opened;
- the limits: how many, how large, how many pixels.
"""

from __future__ import annotations

import base64
import contextlib
import io
import json
import tempfile
from pathlib import Path
from unittest import mock

from django.conf import settings
from django.test import override_settings
from PIL import Image

from origin.models.chat.unified_models import (
    Channel,
    ChannelKind,
    ChannelMember,
    Message,
)
from origin.models.common.team_models import TeamMaster, TeamMembers
from origin.models.note.common_note_models import NotePermissionMaster
from origin.models.note.personal_note_models import PersonalNoteMaster
from origin.models.project.prj_models import ProjectMaster, ProjectMembers
from origin.models.task.task_models import TaskComments, TaskMaster
from origin.services import member_events
from origin.views.public.mcp.pictures import find, read

from .media_support import remove_media_root
from .test_mcp_endpoint import McpBase

_MEDIA = tempfile.mkdtemp(prefix="mcp-pictures-")
HOST = "http://testserver"


def tearDownModule():
    remove_media_root(_MEDIA)


def picture_bytes(size=(40, 20), fmt="PNG", color=(200, 30, 30), **save) -> bytes:
    out = io.BytesIO()
    Image.new("RGB", size, color).save(out, fmt, **save)
    return out.getvalue()


def store(path: str, data: bytes | None = None) -> str:
    """Put a file in media storage and give the address a body holds for it."""
    target = Path(_MEDIA, path)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(picture_bytes() if data is None else data)
    return f"{HOST}{settings.MEDIA_URL}{path}"


def image(url: str, **props) -> dict:
    return {"type": "image", "props": {"url": url, **props}, "children": []}


def para(text: str) -> dict:
    return {"type": "paragraph", "content": [{"type": "text", "text": text, "styles": {}}]}


@override_settings(MEDIA_ROOT=_MEDIA)
class PicturesBase(McpBase):
    def setUp(self):
        super().setUp()
        self._key()

    def put(self, *blocks, task=None):
        task = task or self.task
        TaskMaster.objects.filter(pk=task.pk).update(content=list(blocks))

    def own(self, name="a.png", data=None, task=None) -> str:
        return store(f"tasks/{(task or self.task).task_id}/{name}", data)

    def ask(self, **args):
        args = args or {"task_id": "WRD-7"}
        return self._result(self._call("get_pictures", args))

    def answer(self, result) -> dict:
        self.assertFalse(result["isError"], result)
        text = result["content"][0]["text"]
        return json.loads(text[text.index("{") :])

    def images(self, result) -> list[Image.Image]:
        return [
            Image.open(io.BytesIO(base64.b64decode(c["data"])))
            for c in result["content"]
            if c["type"] == "image"
        ]

    def not_sent(self, result) -> str:
        self.assertEqual(self.images(result), [])
        return self.answer(result)["pictures"][0]["not_sent"]


class SeeingPicturesTests(PicturesBase):
    def test_a_picture_in_the_description_comes_as_image_content(self):
        self.put(para("see"), image(self.own(), name="Screen.png"))
        result = self.ask()
        self.assertNotIn("structuredContent", result)
        self.assertEqual([c["type"] for c in result["content"]], ["text", "text", "image"])
        self.assertEqual(result["content"][1]["text"], "Picture 1:")
        self.assertEqual(result["content"][2]["mimeType"], "image/png")
        self.assertEqual(self.images(result)[0].size, (40, 20))
        row = self.answer(result)["pictures"][0]
        self.assertEqual(
            row, {"number": 1, "in": "description", "name": "Screen.png", "sent": True}
        )
        self.assertNotIn(result["content"][2]["data"], result["content"][0]["text"])

    def test_comment_pictures_count_too_also_a_comment_that_is_only_a_picture(self):
        self.put(image(self.own("a.png")))
        comment = TaskComments.objects.create(
            task=self.task,
            sender=self.user,
            comment_id=1,
            comment_body=[image(self.own("b.png", picture_bytes((30, 30))))],
        )
        result = self.ask()
        self.assertEqual([i.size for i in self.images(result)], [(40, 20), (30, 30)])
        self.assertEqual(self.answer(result)["pictures"][1]["comment_id"], comment.comment_id)
        text, _ = self._tool_text(self._call("get_task", {"task_id": "WRD-7"}))
        self.assertIn("2 picture(s), some in comment(s) 1. To see them", text)
        one = self.ask(task_id="WRD-7", comment_id=comment.comment_id)
        self.assertEqual([i.size for i in self.images(one)], [(30, 30)])

    def test_get_task_says_there_are_pictures_and_only_then(self):
        self.put(para("no pictures"))
        text, _ = self._tool_text(self._call("get_task", {"task_id": "WRD-7"}))
        self.assertNotIn("get_pictures", text)
        self.put(image(self.own()), image("https://example.com/media/tasks/1/x.png"))
        result = self._result(self._call("get_task", {"task_id": "WRD-7"}))
        self.assertEqual(
            result["structuredContent"]["pictures"],
            f"1 picture(s). To see them call `get_pictures` with `task_id` {self.task.task_id}.",
        )

    def test_a_notes_pictures(self):
        note = PersonalNoteMaster.objects.create(
            team=self.team, owner=self.user, title="N", body=[para("x")]
        )
        NotePermissionMaster.objects.create(
            team=self.team, user=self.user, note_id=note.note_id, note_type=1, role_id=1
        )
        note.body = [image(store(f"notes/personal/{note.note_id}/n.png"))]
        note.save(update_fields=["body"])
        args = {"note_type": "personal", "note_id": note.note_id}
        text, _ = self._tool_text(self._call("get_note", args))
        self.assertIn("1 picture(s). To see them call `get_pictures`", text)
        self.assertEqual(len(self.images(self.ask(**args))), 1)

    def test_the_item_looked_at_is_the_task_or_the_note(self):
        note = member_events.subjects("get_pictures", {"note_id": 3, "note_type": "personal"})
        task = member_events.subjects("get_pictures", {"task_id": 7})
        self.assertEqual((note, task), ([("note", "personal:3")], [("task", "7")]))

    def test_a_read_only_key_may_look(self):
        self.put(image(self.own()))
        self._key(scope="read")
        self.assertEqual(len(self.images(self.ask())), 1)

    def test_a_file_block_that_is_a_picture_and_one_that_is_not(self):
        self.put(
            {"type": "file", "props": {"url": self.own(), "name": "shot.PNG"}},
            {"type": "file", "props": {"url": self.own("r.pdf", b"%PDF-1"), "name": "r.pdf"}},
        )
        self.assertEqual(self.answer(self.ask())["pictures_total"], 1)


class AccessTests(PicturesBase):
    """A body can hold any address: the file's own rule decides, not the text it stands in."""

    def hidden_task(self, team=None, owner=None, member=False):
        team, owner = team or self.team, owner or self.user2
        project = ProjectMaster.objects.create(
            team=team, project_name="Secret", owner=owner, project_system_user=owner
        )
        ProjectMembers.objects.create(team=team, project=project, attendee=owner)
        if member:
            ProjectMembers.objects.create(team=team, project=project, attendee=self.user)
        return TaskMaster.objects.create(
            team=team, project=project, title="Secret", status="Open", reporter=owner
        )

    def test_a_task_you_cannot_read_gives_nothing(self):
        theirs = self.hidden_task()
        self.put(image(self.own(task=theirs)), task=theirs)
        result = self.ask(task_id=theirs.task_id)
        self.assertTrue(result["isError"])
        self.assertEqual(self.images(result), [])

    def test_an_address_of_a_task_you_cannot_read_pasted_into_your_own(self):
        theirs = self.hidden_task()
        self.put(image(self.own(task=theirs)))
        self.assertEqual(self.not_sent(self.ask()), "it is not available to you")

    def test_an_address_of_another_persons_note(self):
        note = PersonalNoteMaster.objects.create(team=self.team, owner=self.user2, title="Theirs")
        self.put(image(store(f"notes/personal/{note.note_id}/n.png")))
        self.assertEqual(self.not_sent(self.ask()), "it is not available to you")

    def test_a_file_of_your_other_team_is_out_of_this_connections_reach(self):
        other = TeamMaster.objects.create(team_name="Other", owner=self.user)
        TeamMembers.objects.create(team=other, attendee=self.user)
        task = self.hidden_task(team=other, owner=self.user, member=False)
        self.assertTrue(read._may_read_media(f"tasks/{task.task_id}/a.png", str(self.user.id)))
        self.put(image(self.own(task=task)))
        self.assertEqual(self.not_sent(self.ask()), "it is not available to you")

    def test_an_address_naming_an_impossible_id_is_only_not_available(self):
        huge = "9" * 30
        for path in (f"tasks/{huge}/a.png", f"notes/task/{huge}/a.png", "chats/no-uuid/inline/a"):
            self.put(image(f"{HOST}/media/{path}"))
            self.assertEqual(self.not_sent(self.ask()), "it is not available to you", path)

    def test_an_outside_address_is_never_opened(self):
        self.put(image("https://example.com/media/tasks/1/x.png"), image("data:image/png;base64,x"))
        with mock.patch.object(read, "default_storage") as storage:
            result = self.ask()
        storage.open.assert_not_called()
        self.assertEqual(self.images(result), [])
        self.assertEqual(
            {p["not_sent"] for p in self.answer(result)["pictures"]},
            {"it is not stored in Genos, and Genos does not fetch it"},
        )

    def test_what_counts_as_our_own_address(self):
        self.assertEqual(find.media_path("/media/tasks/1/a%20b.png?w=800"), "tasks/1/a b.png")
        for url in (
            "/media/tasks/../user_profiles/x.png",
            "/media/tasks/%2e%2e/%2e%2e/etc/passwd",
            "/media/_small/800/tasks/1/a.png",
            "/static/tasks/1/a.png",
            "ftp://testserver/media/tasks/1/a.png",
            "https://media4.giphy.com/media/abc/giphy.gif",
        ):
            self.assertIsNone(find.media_path(url), url)
        # A path that climbs is judged where it lands, as `/media/` does.
        self.assertEqual(find.media_path("/media/tasks/1/../2/a.png"), "tasks/2/a.png")


class ChatPictureTests(PicturesBase):
    """A task made from a thread holds the pictures of that chat."""

    def test_only_a_member_of_the_chat_gets_its_picture(self):
        channel = Channel.objects.create(team=self.team, kind=ChannelKind.GM, title="Room")
        ChannelMember.objects.create(channel=channel, user=self.user2)
        self.put(image(store(f"chats/{channel.id}/inline/c.png")))
        self.assertEqual(self.not_sent(self.ask()), "it is not available to you")
        ChannelMember.objects.create(channel=channel, user=self.user)
        self.assertEqual(len(self.images(self.ask())), 1)

    def test_a_file_whose_message_moved_to_another_team_is_out_of_reach(self):
        here = Channel.objects.create(team=self.team, kind=ChannelKind.GM, title="Here")
        other = TeamMaster.objects.create(team_name="Other", owner=self.user)
        TeamMembers.objects.create(team=other, attendee=self.user)
        there = Channel.objects.create(team=other, kind=ChannelKind.GM, title="There")
        for channel in (here, there):
            ChannelMember.objects.create(channel=channel, user=self.user)
        message = Message.objects.create(channel=there, sender=self.user, body=[], seq=1)
        path = f"chats/{here.id}/messages/{message.id}/m.png"
        self.put(image(store(path)))
        self.assertTrue(read._may_read_media(path, str(self.user.id)))
        self.assertEqual(self.not_sent(self.ask()), "it is not available to you")


class LimitTests(PicturesBase):
    def test_at_most_four_and_the_numbers_pick_others(self):
        self.put(*[image(self.own(f"{n}.png", picture_bytes((10 + n, 10)))) for n in range(6)])
        self.assertEqual([i.width for i in self.images(self.ask())], [10, 11, 12, 13])
        picked = self.ask(task_id="WRD-7", numbers=[6, 5])
        self.assertEqual([i.width for i in self.images(picked)], [14, 15])
        for numbers, words in (([1, 2, 3, 4, 5], "at most 4"), ([7], "no picture 7")):
            result = self.ask(task_id="WRD-7", numbers=numbers)
            self.assertTrue(result["isError"])
            self.assertIn(words, result["content"][0]["text"])

    def test_a_number_without_end_is_refused_in_words(self):
        self.put(image(self.own()))
        for args in ({"numbers": [float("1e999")]}, {"comment_id": float("1e999")}):
            body = json.dumps(
                {
                    "jsonrpc": "2.0",
                    "id": 1,
                    "method": "tools/call",
                    "params": {"name": "get_pictures", "arguments": {"task_id": "WRD-7", **args}},
                }
            ).replace("Infinity", "1e999")
            result = self._result(
                self.client.post(self._url(), body, content_type="application/json")
            )
            self.assertIn("whole number", result["content"][0]["text"])

    def test_one_of_task_and_note(self):
        for args in ({"comment_id": 1}, {"task_id": "WRD-7", "note_id": 1, "note_type": "task"}):
            self.assertTrue(self.ask(**args)["isError"], args)

    def test_a_large_picture_is_made_small(self):
        self.put(image(self.own(data=picture_bytes((3000, 2000)))))
        (sent,) = self.images(self.ask())
        self.assertLessEqual(max(sent.size), read.MAX_SIDE)
        self.assertLessEqual(sent.width * sent.height, read.MAX_AREA)
        self.assertAlmostEqual(sent.width / sent.height, 1.5, places=2)

    def test_a_picture_that_stays_heavy_is_sent_as_a_smaller_jpeg(self):
        noise = Image.effect_noise((1200, 900), 100).convert("RGB")
        out = io.BytesIO()
        noise.save(out, "PNG")
        self.put(image(self.own(data=out.getvalue())))
        with mock.patch.object(read, "MAX_SENT_BYTES", 100_000):
            result = self.ask()
        block = result["content"][2]
        self.assertEqual(block["mimeType"], "image/jpeg")
        self.assertLessEqual(len(base64.b64decode(block["data"])), 100_000)

    def test_the_uploads_metadata_is_left_behind_and_the_picture_stands_upright(self):
        exif = Image.Exif()
        exif[0x0112] = 6  # stored lying on its side
        exif[0x010E] = "where this was taken"
        self.put(image(self.own("a.jpg", picture_bytes(fmt="JPEG", exif=exif))))
        (sent,) = self.images(self.ask())
        self.assertEqual(sent.size, (20, 40))
        self.assertEqual(dict(sent.getexif()), {})

    def test_gif_and_webp_come_as_png(self):
        self.put(
            image(self.own("a.gif", picture_bytes(fmt="GIF"))),
            image(self.own("b.webp", picture_bytes(fmt="WEBP"))),
        )
        self.assertEqual([i.format for i in self.images(self.ask())], ["PNG", "PNG"])

    def test_what_is_not_opened_says_why(self):
        bomb = picture_bytes((200, 200))
        cases = (
            (self.own("big.png", bomb), {"MAX_SOURCE_PIXELS": 10_000}, "too many pixels"),
            (
                self.own("big.jpg", picture_bytes((200, 200), "JPEG")),
                {"MAX_JPEG_PIXELS": 10_000},
                "too many pixels",
            ),
            (self.own("heavy.png"), {"MAX_SOURCE_BYTES": 10}, "too large"),
            (self.own("svg.png", b"<svg/>"), {}, "not a PNG, JPEG, GIF or WebP"),
            (self.own("torn.png", picture_bytes()[:50]), {}, "does not decode"),
            (f"{HOST}/media/tasks/{self.task.task_id}/gone.png", {}, "no longer there"),
        )
        for url, limits, words in cases:
            self.put(image(url))
            with mock.patch.multiple(read, **limits) if limits else contextlib.nullcontext():
                self.assertIn(words, self.not_sent(self.ask()), url)

    def test_see_through_parts_are_white_and_print_colours_open(self):
        clear = io.BytesIO()
        Image.new("RGBA", (10, 10), (0, 0, 0, 0)).save(clear, "PNG")
        printed = io.BytesIO()
        Image.new("CMYK", (10, 10), (0, 0, 0, 0)).save(printed, "JPEG")
        self.put(
            image(self.own("a.png", clear.getvalue())),
            image(self.own("b.jpg", printed.getvalue())),
        )
        for sent in self.images(self.ask()):
            self.assertEqual(sent.convert("RGB").getpixel((5, 5)), (255, 255, 255))
