"""Markdown escapes: a body that is read and written back keeps its text (MIP-4011).

`blocks_to_markdown` puts a backslash before what `markdown_to_blocks` would otherwise read as
formatting, and `markdown_to_blocks` reads the backslash. Text that reads back as typed without one
is rendered byte for byte as it is.
"""

import random
import time
import uuid

from django.test import SimpleTestCase

from origin.search_engine.agent.tools import add_comment, create_note, update_note
from origin.search_engine.agent.tools.base import ToolContext
from origin.search_engine.agent.tools.blocknote_md import (
    markdown_to_blocks,
    task_body_blocks,
    todo_notes_blocks,
)
from origin.search_engine.agent.tools.blocknote_render import blocks_to_markdown
from origin.search_engine.agent.tools.plan_task_bodies import (
    built_in_body,
    minimal_body,
    templated_body,
)
from origin.search_engine.agent.tools.task_body_edit import append_blocks, replace_in_body
from origin.views.public.mcp.draft_write.message_markdown import message_blocks

_URL = "https://example.com/x"


def _text(value, *styles):
    return {"type": "text", "text": value, "styles": dict.fromkeys(styles, True)}


def _block(btype, content, **props):
    return {"type": btype, "props": props, "content": content, "children": []}


def _table(cells):
    return {
        "type": "table",
        "props": {},
        "content": {"type": "tableContent", "rows": [{"cells": row} for row in cells]},
        "children": [],
    }


def _paragraph(content):
    return [_block("paragraph", content)]


# Every place literal text can sit in a body.
_KINDS = {
    "paragraph": _paragraph,
    "heading": lambda c: [_block("heading", c, level=2)],
    "bullet": lambda c: [_block("bulletListItem", c)],
    "numbered": lambda c: [_block("numberedListItem", c)],
    "checkbox": lambda c: [_block("checkListItem", c, checked=False)],
    "quote": lambda c: [_block("quote", c)],
    "table cell": lambda c: [_table([[[_text("h")], [_text("i")]], [c, [_text("z")]]])],
    "link label": lambda c: _paragraph([{"type": "link", "href": _URL, "content": c}]),
}


def _runs(nodes):
    """Inline content without the split into nodes: neighbouring text of one style is one run."""
    out = []
    for node in nodes:
        if node["type"] == "text":
            if not node["text"]:
                continue
            styles = tuple(sorted(node["styles"]))
            if out and out[-1][0] == "text" and out[-1][2] == styles:
                out[-1] = ("text", out[-1][1] + node["text"], styles)
            else:
                out.append(("text", node["text"], styles))
        elif node["type"] == "link":
            out.append(("link", node["href"], tuple(_runs(node["content"]))))
        else:
            out.append((node["type"], str(node.get("content") or "")))
    return out


def _shape(blocks):
    out = []
    for block in blocks:
        content = block.get("content")
        if block["type"] == "table":
            content = [
                [_runs(c["content"] if isinstance(c, dict) else c) for c in row["cells"]]
                for row in content["rows"]
            ]
        else:
            content = _runs(content or [])
        out.append((block["type"], content, _shape(block.get("children") or [])))
    return out


class _Base(SimpleTestCase):
    def assert_reads_back(self, blocks):
        markdown = blocks_to_markdown(blocks)
        back = markdown_to_blocks(markdown)
        self.assertEqual(_shape(back), _shape(blocks), markdown)
        self.assertEqual(blocks_to_markdown(back), markdown, "a second trip changed the markdown")
        return markdown

    def assert_everywhere(self, *texts):
        for text in texts:
            for kind, make in _KINDS.items():
                with self.subTest(text=text, kind=kind):
                    self.assert_reads_back(make([_text(text)]))

    def assert_written_as(self, markdown, text):
        blocks = markdown_to_blocks(markdown)
        self.assertEqual(_shape(blocks), _shape(_paragraph([_text(text)])), markdown)


class EachCharacterTests(_Base):
    def test_asterisk(self):
        self.assert_written_as(r"\*\*word\*\*", "**word**")
        self.assert_everywhere("a **word** b", "*word*", "2*3*4", "***", "**/*.py and *.ts")

    def test_underscore(self):
        self.assert_written_as(r"\_word\_", "_word_")
        self.assert_everywhere("_word_", "see __init__.py now", "___")

    def test_backtick(self):
        self.assert_written_as(r"\`word\`", "`word`")
        self.assert_everywhere("run `ls` now", "``a``", "```not a fence", "a ` b ` c")

    def test_square_bracket(self):
        self.assert_written_as(r"\[docs](u) \[task:12]", "[docs](u) [task:12]")
        self.assert_everywhere(
            "[docs](https://example.com)", "see [task:12] here", "a [b] c](d)", "![x](y)"
        )

    def test_hash_at_the_start_of_a_line(self):
        self.assert_written_as(r"\# word", "# word")
        self.assert_everywhere("# not a heading", "### not either")

    def test_backslash(self):
        self.assert_written_as(r"a\\b", r"a\b")
        self.assert_written_as("a\\\\", "a\\")
        self.assert_everywhere(
            r"a\*b",
            "ends with \\",
            "two at the end \\\\",
            r"\\server\share",
            r"C:\_tmp",
            r"\d+\.\d+",
        )

    def test_tilde(self):
        self.assert_written_as(r"\~\~word\~\~", "~~word~~")
        self.assert_everywhere("~~not struck~~", "~~~")

    def test_dollar(self):
        self.assert_written_as(r"\$x$", "$x$")
        self.assert_everywhere("$x$ stays text", r"a \$ b")

    def test_other_line_starts(self):
        self.assert_everywhere(
            "- not a list",
            "* not a list",
            "+ not a list",
            "> not a quote",
            "1. not numbered",
            "2) not numbered",
            "---",
            "- - -",
            "--",
            "[ ] not a box",
            "[x] not a box",
        )

    def test_a_block_like_line_after_a_line_break_keeps_its_line_and_its_characters(self):
        for second in ("- item", "# heading", "> quote", "1. one", "```", "$$x$$", "---"):
            with self.subTest(second=second):
                self.assert_reads_back(_paragraph([_text(f"intro\n{second}")]))

    def test_a_table_typed_into_one_paragraph_stays_a_paragraph(self):
        self.assert_reads_back(_paragraph([_text("a | b\n--- | ---")]))

    def test_other_line_breaks_in_a_paragraph_join_as_before(self):
        self.assert_written_as("one\ntwo", "one two")
        self.assert_written_as("one\n\\*two\\*", "one *two*")


# Read as typed, and written back as typed, with no backslash added.
_AS_TYPED = (
    "Hello world.",
    "snake_case_name and __dunder",
    "2 * 3 = 6",
    "one * only, it`s fine",
    "a[0], [WIP] and [1]",
    r"C:\Users\ken",
    "#hashtag and #MIP-12",
    "costs $5 and $10",
    "1.5 is not a list, -5 degrees",
    "a > b, f(x) = y | z, c# + d",
    "run *.py files",
    "mail a_b@example.com",
    "see https://github.com/o/r/blob/main/app/__init__.py now",
    "https://example.com/_next_/a_b_/$1?x=*",
    "日本語の文章です（テスト）。",
    "(1) first: yes! ok?",
)


class UnchangedTextTests(_Base):
    def test_text_that_needs_no_escape_is_rendered_byte_for_byte(self):
        for text in _AS_TYPED:
            with self.subTest(text=text):
                self.assertEqual(self.assert_reads_back(_paragraph([_text(text)])), text)

    def test_formatting_renders_as_before(self):
        markdown = "a **bold** *italic* ~~struck~~ `code_x*` [link](https://x.com/a_b) $x_1$"
        self.assertEqual(blocks_to_markdown(markdown_to_blocks(markdown)), markdown)

    def test_a_backslash_at_the_end_is_only_doubled_where_it_would_be_a_break(self):
        for kind, make in _KINDS.items():
            with self.subTest(kind=kind):
                markdown = self.assert_reads_back(make([_text("C:\\")]))
                self.assertEqual(
                    "C:\\\\" in markdown, kind in ("paragraph", "link label"), markdown
                )


class BesideOtherRulesTests(_Base):
    def test_italic_closing_after_an_address_before_japanese_punctuation(self):
        content = markdown_to_blocks("_詳細は https://example.com_。")[0]["content"]
        self.assertEqual(
            _runs(content),
            [("text", "詳細は https://example.com", ("italic",)), ("text", "。", ())],
        )

    def test_a_code_span_wrapped_over_two_lines_stays_one(self):
        content = markdown_to_blocks("`a\n\\# b`")[0]["content"]
        self.assertEqual(_runs(content), [("text", "a \\# b", ("code",))])

    def test_a_default_task_body_keeps_the_backslashes_of_its_title(self):
        title = r"Clean C:\_tmp and \d+\.\d+"
        template = [_block("heading", [_text("Summary")], level=3)]
        for markdown in (
            minimal_body(title),
            built_in_body("default", title),
            templated_body(template, title),
        ):
            with self.subTest(markdown=markdown):
                runs = [r for b in markdown_to_blocks(markdown) for r in _runs(b["content"])]
                self.assertIn(("text", title, ()), runs)


class CodeAndMathTests(_Base):
    def test_nothing_is_escaped_inside_inline_code(self):
        for source in (r"a\*b _x_ [y](z) # \\", "C:\\", "a`b", "`", r"\`"):
            with self.subTest(source=source):
                markdown = self.assert_reads_back(_paragraph([_text(source, "code")]))
                self.assertIn(source, markdown)

    def test_nothing_is_escaped_inside_a_code_block(self):
        source = "a\\*b\n# not\n- [x](y) \\\\"
        markdown = self.assert_reads_back([_block("codeBlock", [_text(source)], language="python")])
        self.assertEqual(markdown, f"```python\n{source}\n```")

    def test_nothing_is_escaped_inside_math(self):
        for source in (r"\{x\}", r"a \$ b", "a_1*b_2", r"x \\ y"):
            with self.subTest(source=source):
                node = {"type": "math", "props": {}, "content": source}
                markdown = self.assert_reads_back(_paragraph([_text("m "), node]))
                self.assertEqual(markdown, f"m ${source}$")
                self.assertEqual(markdown_to_blocks(markdown)[0]["content"][1]["content"], source)

    def test_a_backslash_in_code_is_literal_and_an_escaped_backtick_opens_nothing(self):
        self.assertEqual(
            _runs(markdown_to_blocks(r"`a\*b` `C:\`")[0]["content"]),
            [("text", r"a\*b", ("code",)), ("text", " ", ()), ("text", "C:\\", ("code",))],
        )
        self.assert_written_as(r"\`not code\`", "`not code`")


class NextToFormattingTests(_Base):
    def test_literal_characters_beside_markers(self):
        link = {"type": "link", "href": _URL, "content": [_text("docs")]}
        cases = (
            [_text("a*", "bold")],
            [_text("a ** b", "bold")],
            [_text("_x_", "italic")],
            [_text("see [ "), link],
            [_text("a`"), _text("x", "code")],
            [_text("a\\"), _text("x", "bold")],
            [_text("a\\"), _text("x", "code")],
            [_text("a*"), _text("x", "bold")],
            [_text("a~"), _text("x", "strike")],
            [_text("!"), link],
            [_text("# "), _text("x", "bold")],
            [_text("see https://x.com/a_b", "italic")],
            [_text("https://x.com/", "bold"), _text("*")],
        )
        for content in cases:
            with self.subTest(content=content):
                self.assert_reads_back(_paragraph(content))

    def test_a_chip_survives_a_title_with_code_and_a_backslash(self):
        chip = {
            "type": "hashTask",
            "props": {"taskId": "12", "displayId": "MIP-1", "title": "Fix `get_note` in C:\\"},
        }
        markdown = blocks_to_markdown(_paragraph([_text("see [ "), chip, _text(" *now*")]))
        back = markdown_to_blocks(
            markdown,
            entity_chip_resolver=lambda token: dict(chip) if token == "task:12" else None,
        )
        content = back[0]["content"]
        self.assertEqual([n["type"] for n in content], ["text", "hashTask", "text"], markdown)
        self.assertEqual(content[0]["text"], "see [ ")
        self.assertEqual(content[2]["text"], " *now*")

    def test_a_link_address_keeps_its_backslashes(self):
        link = {"type": "link", "href": r"https://example.com/a\_b", "content": [_text("docs")]}
        markdown = self.assert_reads_back(_paragraph([link]))
        self.assertEqual(markdown, r"[docs](https://example.com/a\_b)")
        link["href"] = "https://example.com/a\\"
        back = markdown_to_blocks(blocks_to_markdown(_paragraph([link])))
        self.assertEqual(back[0]["content"][0]["href"], "https://example.com/a%5C")

    def test_an_escaped_at_sign_mentions_nobody(self):
        blocks = markdown_to_blocks(
            r"[\@Ken](user:1)", entity_chip_resolver=lambda token: {"type": "mention", "props": {}}
        )
        self.assertNotIn("mention", [n["type"] for n in blocks[0]["content"]])

    def test_a_typed_token_does_not_become_a_chip(self):
        markdown = blocks_to_markdown(_paragraph([_text("see [task:12] and [x](task:12)")]))
        back = markdown_to_blocks(
            markdown, entity_chip_resolver=lambda token: {"type": "hashTask", "props": {}}
        )
        self.assertEqual([n["type"] for n in back[0]["content"]], ["text"], markdown)

    def test_a_backslash_hard_break_is_still_a_break(self):
        self.assert_written_as("a\\\nb", "a b")
        self.assert_written_as("a\\\\\nb", "a\\ b")


class WritePathTests(SimpleTestCase):
    """Task bodies, comments, notes, to-do notes and chat drafts read the same escapes."""

    def test_every_write_path_reads_escapes(self):
        ctx = ToolContext(team_id=str(uuid.uuid4()), user_id=str(uuid.uuid4()))
        source = r"\*\*a\*\* snake\_case\_ \[x](y) \`z\` \# b\\c"
        want = [("text", r"**a** snake_case_ [x](y) `z` # b\c", ())]
        bodies = {
            "task body": task_body_blocks(source),
            "to-do notes": todo_notes_blocks(source),
            "comment": add_comment._wrap_blocknote(source, ctx),
            "new note": create_note._wrap_blocknote(source, ctx),
            "note edit": update_note._wrap_blocknote(source, ctx),
            "chat draft": message_blocks(source, ctx),
            "body append": append_blocks([], source, None),
        }
        for path, blocks in bodies.items():
            with self.subTest(path=path):
                self.assertEqual(_runs(blocks[0]["content"]), want)

    def test_body_replace_keeps_literal_characters(self):
        body = task_body_blocks(r"2\*3\*4 stays" + "\n\nother")
        shown = blocks_to_markdown(body).split("\n\n")[0]
        replaced = replace_in_body(body, shown, shown + " here", None)
        self.assertEqual(_runs(replaced[0]["content"]), [("text", "2*3*4 stays here", ())])


_ALPHABET = "*_~`[]()#\\$|>-+.!: a1"


class FuzzTests(_Base):
    def _word(self, rng, alphabet, longest):
        return "".join(rng.choice(alphabet) for _ in range(rng.randint(1, longest)))

    def test_any_literal_text_reads_back(self):
        rng = random.Random(4011)
        for _ in range(4000):
            text = self._word(rng, _ALPHABET, 14).strip()
            if not text:
                continue
            for kind, make in _KINDS.items():
                with self.subTest(text=text, kind=kind):
                    self.assert_reads_back(make([_text(text)]))

    def test_literal_text_between_styled_runs_reads_back(self):
        rng = random.Random(1040)
        solid = _ALPHABET.replace(" ", "")
        for _ in range(3000):
            words = []
            for _ in range(rng.randint(1, 3)):
                styles = rng.choice(((), ("bold",), ("italic",), ("strike",), ("code",)))
                # A styled run is a word, as an editor selection mostly is.
                alphabet = solid if not styles or styles == ("code",) else "*_~`[]#\\a1"
                word = "a" * bool(styles) + self._word(rng, alphabet, 5)
                if styles and styles != ("code",):
                    word += "a"
                if styles == ("code",) and "``" in word:
                    continue  # its fence opens a code block at a line start (not escaping)
                words.append(_text(word, *styles))
            if not words:
                continue
            content = [words[0]]
            for word in words[1:]:
                content += [_text(" "), word]
            for kind, make in _KINDS.items():
                if kind == "link label" and any(n["styles"].get("code") for n in content):
                    continue  # a code span inside a link label does not read back (not escaping)
                with self.subTest(content=content, kind=kind):
                    self.assert_reads_back(make(content))


class HostileTextTests(SimpleTestCase):
    def test_many_lines_that_could_open_a_formula_are_rendered_in_passing(self):
        started = time.process_time()
        blocks_to_markdown(_paragraph([_text("$$x\n" * 20_000)]))
        self.assertLess(time.process_time() - started, 10.0)

    def test_many_backslashes_at_line_ends_in_a_list_item_are_rendered_in_passing(self):
        for kind in ("bullet", "heading"):
            with self.subTest(kind=kind):
                started = time.process_time()
                blocks_to_markdown(_KINDS[kind]([_text("\\\n" * 200_000)]))
                self.assertLess(time.process_time() - started, 10.0)

    def test_long_runs_of_escapes_are_read_and_rendered_in_passing(self):
        texts = (
            "\\" * 200_000,
            "\\`" * 100_000,
            "\\[" * 100_000,
            "`" * 100_000,
            "[" * 100_000,
            "*a " * 40_000,
            "_a_ " * 30_000,
            "](" * 60_000,
            "http://" * 30_000,
        )
        for text in texts:
            with self.subTest(text=text[:8]):
                started = time.process_time()
                markdown_to_blocks(text)
                blocks_to_markdown(_paragraph([_text(text)]))
                self.assertLess(time.process_time() - started, 10.0)
