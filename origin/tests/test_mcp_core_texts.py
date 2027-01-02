"""MIP-4306: what the `core` endpoint's tool texts say is true for a client that connects there.

A tool text that names a tool `core` does not have says where that tool is, and no tool text
states a plan, a price or a quota: those change, and the refusal that hits one says what to do.
"""

import re

from django.conf import settings
from django.test import SimpleTestCase, override_settings

from origin.models.common.api_key_models import SCOPE_WRITE
from origin.views.public.mcp import surfaces, tools

_ALL_ON = {name: True for name, value in settings.SEARCH_ENGINE.items() if isinstance(value, bool)}


def _strings(node):
    """Every description in a published schema."""
    if isinstance(node, dict):
        for key, value in node.items():
            if key == "description" and isinstance(value, str):
                yield value
            else:
                yield from _strings(value)
    elif isinstance(node, list):
        for item in node:
            yield from _strings(item)


def _sentences(text):
    return re.split(r"(?<=[.!?])\s+", text)


def _core_texts():
    listed = tools.visible_tools(SCOPE_WRITE, allow_destructive=True, surface=surfaces.CORE)
    for tool in listed:
        for kind in ("api_key", "oauth"):
            yield tool.name, tools.description_for(tool, kind)
        for text in _strings(tools.input_schema(tool)):
            yield tool.name, text


def _unsaid_names():
    """(core tool, tool it names, sentence) for each name `core` does not have, said bare."""
    elsewhere = {t.name for t in tools.CATALOG} - set(surfaces.CORE_TOOLS)
    names = re.compile(r"\b(%s)\b" % "|".join(sorted(elsewhere, key=len, reverse=True)))
    return sorted(
        {
            (tool, match, sentence)
            for tool, text in _core_texts()
            for sentence in _sentences(text)
            if surfaces.ELSEWHERE not in sentence
            for match in names.findall(sentence)
        }
    )


class CoreToolTextTests(SimpleTestCase):
    maxDiff = None

    def test_the_names_said_are_on_core_or_said_to_be_elsewhere(self):
        with override_settings(GENOS_SKILLS=False, HTML_NOTES=False, HTML_NOTE_UPLOAD=False):
            self.assertEqual(_unsaid_names(), [])

    def test_and_with_every_switch_on(self):
        with override_settings(
            GENOS_SKILLS=True,
            HTML_NOTES=True,
            HTML_NOTE_UPLOAD=True,
            SEARCH_ENGINE={**settings.SEARCH_ENGINE, **_ALL_ON},
        ):
            self.assertEqual(_unsaid_names(), [])

    def test_no_plan_price_or_quota(self):
        plan = re.compile(
            r"\b(Free|Core|Pro|Team|Business|Enterprise)\s+plan\b"
            r"|\bon (Free|Core|Pro)\b"
            r"|\bplans?\b[^.]*\b(Free|Core|Pro)\b"
            r"|\b\d+(\.\d+)?\s?(MB|GB)\b"
            r"|\b(saves?|calls?|requests?)\s+(an|per)\s+hour\b"
            r"|\$\d"
        )
        with override_settings(HTML_NOTES=True, HTML_NOTE_UPLOAD=True):
            said = sorted(
                {
                    (tool, s)
                    for tool, text in _core_texts()
                    for s in _sentences(text)
                    if plan.search(s)
                }
            )
        self.assertEqual(said, [])


class SayWhereTests(SimpleTestCase):
    NAMES = re.compile(r"\b(assign_task|list_sprints)\b")

    def say(self, text):
        return surfaces.say_where(text, self.NAMES)

    def test_a_sentence_says_it_once_for_all_it_names(self):
        self.assertEqual(
            self.say("Use `assign_task` or `list_sprints`, e.g. list_sprints. Then stop."),
            "Use `assign_task` or `list_sprints`, e.g. list_sprints "
            "(not on `core`: `assign_task`, `list_sprints`). Then stop.",
        )

    def test_a_text_with_no_period_and_one_that_already_says_it(self):
        self.assertEqual(
            self.say("From `list_sprints`"),
            "From `list_sprints` (not on `core`: `list_sprints`)",
        )
        said = "It is not on `core`: `assign_task`."
        self.assertEqual(self.say(said), said)
        self.assertEqual(self.say("Nothing\n\nto say here."), "Nothing\n\nto say here.")

    def test_a_core_tool_says_it_on_every_endpoint_in_words_true_on_each(self):
        """`list_milestones` and `manage_milestone` are both on `/mcp/projects`, so the words are
        about `core` and do not call the other tool unavailable where the text is read."""
        text = tools.description_for(tools.BY_NAME["list_milestones"])
        self.assertIn("(not on `core`: `manage_milestone`)", text)
        self.assertNotIn("full endpoint only", text)
