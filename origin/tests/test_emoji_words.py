from django.test import SimpleTestCase

from origin.services.emoji_words import reaction_by_name, said_by_name


def emoji(name):
    return {"type": "customEmoji", "props": {"name": name, "url": "/u"}}


class SaidByNameTests(SimpleTestCase):
    def test_only_the_bodys_own_emoji_are_said(self):
        body = [
            {
                "type": "paragraph",
                "content": [emoji("party")],
                "children": [{"type": "paragraph", "content": [emoji("done2")], "children": []}],
            },
            {
                "type": "table",
                "content": {
                    "type": "tableContent",
                    "rows": [{"cells": [{"type": "tableCell", "content": [emoji("yes")]}]}],
                },
            },
        ]
        self.assertEqual(
            said_by_name(":party: :done2::yes: :nope: 10:30:45", body),
            "party done2yes :nope: 10:30:45",
        )

    def test_a_text_without_a_body_stays(self):
        for body in (None, [], {}, "x"):
            self.assertEqual(said_by_name(":done2:", body), ":done2:")
        self.assertEqual(said_by_name(None, None), "")

    def test_a_reaction(self):
        self.assertEqual(reaction_by_name(":done2:"), "done2")
        self.assertEqual(reaction_by_name("👍"), "👍")
        self.assertEqual(reaction_by_name(""), "")
