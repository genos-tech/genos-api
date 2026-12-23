"""MIP-2055: "Closes MIP-n" / "Part of MIP-n" in a PR title or description links the task.

Parser cases first (pure), then the webhook: links, closes on merge like a branch id, never closes
for "Part of", stays inside the registrar's teams, and the merge comment names the rule.
"""

from __future__ import annotations

import json

from django.test import SimpleTestCase, override_settings

from origin.models.common.team_models import TeamMaster, TeamMembers
from origin.models.common.user_models import GithubWebhookRegistration
from origin.models.task.task_delivery_models import (
    TaskDelivery,
    TaskDeliverySource,
    TaskDeliveryState,
)
from origin.models.task.task_models import TaskComments
from origin.services.pr_references import CLOSES, PART_OF, parse_pr_references
from origin.services.task_delivery import record_delivery
from origin.tests.test_github_webhook import WEBHOOK_SECRET, _sign
from origin.tests.test_pr_merge_comment import _text
from origin.tests.test_task_delivery import DeliveryBase, _pr_event


class ParsePrReferencesTests(SimpleTestCase):
    def test_closes_and_part_of(self):
        self.assertEqual(parse_pr_references("", "Closes HK-1"), {"HK-1": CLOSES})
        self.assertEqual(parse_pr_references("", "Part of HK-2"), {"HK-2": PART_OF})

    def test_every_github_closing_word_and_case(self):
        for word in ("close", "Closes", "CLOSED", "fix", "Fixes", "fixed", "resolve", "Resolves"):
            self.assertEqual(parse_pr_references("", f"{word} hk-7"), {"HK-7": CLOSES}, word)
        self.assertEqual(parse_pr_references("", "PART OF hk-7"), {"HK-7": PART_OF})
        self.assertEqual(parse_pr_references("", "part   of: HK-7"), {"HK-7": PART_OF})

    def test_title_is_read_too(self):
        self.assertEqual(parse_pr_references("Speed up search (Closes HK-3", ""), {"HK-3": CLOSES})

    def test_several_ids_share_the_keyword(self):
        got = parse_pr_references("", "Closes HK-1, HK-2 and HK-3 & HK-4.\nPart of HK-5")
        self.assertEqual(
            got, {"HK-1": CLOSES, "HK-2": CLOSES, "HK-3": CLOSES, "HK-4": CLOSES, "HK-5": PART_OF}
        )

    def test_part_of_wins_over_closes_for_the_same_id(self):
        self.assertEqual(parse_pr_references("Closes HK-1", "Part of HK-1"), {"HK-1": PART_OF})
        self.assertEqual(parse_pr_references("Part of HK-1", "Closes HK-1"), {"HK-1": PART_OF})

    def test_last_or_final_part_of_is_not_part_of(self):
        for text in (
            "last part of HK-1",
            "Second and last part of HK-1.",
            "The FINAL   part of: HK-1",
            "the last\npart of [HK-1](u)",
            "Last part of HK-1, HK-2 and HK-3",
        ):
            self.assertEqual(parse_pr_references("", text), {}, text)
        self.assertEqual(parse_pr_references("Search, final part of HK-1", ""), {})
        for body in (
            "Speed up search (HK-9)\n\nSecond and last part of HK-1; the first was the API.",
            "Done. This is the last part of HK-1.",
            "This PR is the second and final part of HK-1!\r\nTests added.",
            "The UI (last part of HK-1)",
        ):
            self.assertEqual(parse_pr_references("A title", body), {}, body)

    def test_other_sentences_stay_part_of(self):
        for text in (
            "Part of HK-1",
            "First part of HK-1",
            "Second part of HK-1",
            "This is part of HK-1",
            "Last, part of HK-1",
            "At last: part of HK-1",
            "The blast part of HK-1",
            "A semifinal part of HK-1",
            "Not the last part of HK-1",
            "This isn't the final part of HK-1",
            "Not yet the last part of HK-1",
            "Second-to-last part of HK-1",
            "Second last part of HK-1",
            "Next to last part of HK-1",
            "Not really the last part of HK-1",
            "Not the very last part of HK-1",
            "Never the last part of HK-1",
            "Neither the first nor last part of HK-1",
            "Prepares for the final part of HK-1",
            "One before the last part of HK-1",
            "The last part of HK-1 follows in another PR",
            "Last part of HK-1 is still to do.",
            "Is this the last part of HK-1?",
            "Still open, the last part of HK-1.",
            "**Last** part of HK-1",
        ):
            self.assertEqual(parse_pr_references("", text), {"HK-1": PART_OF}, text)

    def test_last_part_of_beside_another_phrase(self):
        self.assertEqual(
            parse_pr_references("", "Closes HK-1. Last part of HK-1."), {"HK-1": CLOSES}
        )
        self.assertEqual(
            parse_pr_references("", "Last part of HK-1. Fixes HK-1."), {"HK-1": CLOSES}
        )
        self.assertEqual(
            parse_pr_references("", "Last part of HK-1. Part of HK-1."), {"HK-1": PART_OF}
        )
        self.assertEqual(
            parse_pr_references("", "Closes HK-2, last part of HK-1"), {"HK-2": CLOSES}
        )

    def test_many_last_and_final_words_are_read_quickly(self):
        import time

        start = time.process_time()
        for body in (
            "last " * 13_000,
            "final" + " " * 60_000,
            "last part " * 6_000,
            "not the last part of HK-9 " * 2_500,
        ):
            parse_pr_references("", body)
        self.assertLess(time.process_time() - start, 1.0)

    def test_an_id_written_as_a_markdown_link(self):
        url = "https://genosai.dev/workspace/tasks/project/1/task/7"
        for label in ("HK-1", "#HK-1"):
            link = f"[{label}]({url})"
            self.assertEqual(parse_pr_references("", f"Part of {link}"), {"HK-1": PART_OF}, label)
            self.assertEqual(parse_pr_references("", f"Closes: {link}."), {"HK-1": CLOSES}, label)

    def test_a_list_of_linked_ids_and_part_of_winning(self):
        body = (
            "Closes [HK-1](https://a.example/1), [#HK-2](task:2) and [HK-3](https://a.example/3).\n"
            "Part of [HK-1](https://a.example/1)"
        )
        self.assertEqual(
            parse_pr_references("", body), {"HK-1": PART_OF, "HK-2": CLOSES, "HK-3": CLOSES}
        )

    def test_a_link_in_code_or_a_comment_is_still_ignored(self):
        body = "`Closes [HK-1](u)`\n<!-- Closes [HK-2](u) -->\n```\nCloses [HK-3](u)\n```"
        self.assertEqual(parse_pr_references("", body), {})

    def test_a_body_of_unfinished_links_is_read_quickly(self):
        # The link pattern must stay linear: the text is anyone's.
        for body in ("[HK-1](" * 9_000, "[" * 60_000, "[HK-1](" + "x" * 60_000):
            self.assertEqual(parse_pr_references("", f"Closes {body}"), {})

    def test_not_a_reference(self):
        for text in (
            "HK-1 is related",  # no keyword
            "Closes #12",  # a GitHub issue, not a task
            "Disclosed HK-1",  # keyword inside a word
            "Closes the HK-1 gap",  # a word between keyword and id
            "Closes HK-1x",  # not an id boundary
            "Closes HK-",  # no number
            "",
        ):
            self.assertEqual(parse_pr_references("", text), {}, text)
        self.assertEqual(parse_pr_references(None, None), {})

    def test_code_and_html_comments_are_ignored(self):
        body = (
            "<!-- Closes HK-1 -->\n`Closes HK-2`\n```\nCloses HK-3\n```\n"
            "~~~\nPart of HK-4\n~~~\nCloses HK-5"
        )
        self.assertEqual(parse_pr_references("", body), {"HK-5": CLOSES})

    def test_adversarial_html_comment_openers_finish_fast(self):
        import time

        start = time.process_time()
        body = "<!--" * 16_000 + " Closes HK-9"
        self.assertEqual(parse_pr_references("", body), {"HK-9": CLOSES})
        self.assertEqual(
            parse_pr_references("", "<!-- a " * 9_000 + "Closes HK-8"), {"HK-8": CLOSES}
        )
        self.assertLess(time.process_time() - start, 1.0)
        # terminated comments still hide ids, several in a row
        self.assertEqual(
            parse_pr_references("", "<!-- Closes HK-1 --> x <!--\nPart of HK-2\n--> Closes HK-3"),
            {"HK-3": CLOSES},
        )

    def test_bounded(self):
        body = "Closes " + ", ".join(f"HK-{n}" for n in range(1, 60))
        self.assertEqual(len(parse_pr_references("", body)), 20)
        self.assertEqual(parse_pr_references("", "x" * 70_000 + " Closes HK-1"), {})


@override_settings(GITHUB_WEBHOOK_SECRET=WEBHOOK_SECRET)
class PrReferenceWebhookTests(DeliveryBase):
    def setUp(self):
        super().setUp()
        GithubWebhookRegistration.objects.create(
            owner="owner", repo="repo", hook_id=1, registered_by=self.user
        )
        self.user.auto_close_on_pr_merge = True
        self.user.save(update_fields=["auto_close_on_pr_merge"])

    def _post(self, payload):
        body = json.dumps(payload).encode()
        res = self.client.post(
            "/api/v2/github/webhook/",
            data=body,
            content_type="application/json",
            HTTP_X_HUB_SIGNATURE_256=_sign(body),
            HTTP_X_GITHUB_EVENT="pull_request",
        )
        self.assertEqual(res.status_code, 200, res.content)
        return res

    def _event(self, action, *, body="", title="Some work", ref="feature/no-id", **kw):
        payload = _pr_event(action, title=title, ref=ref, **kw)
        payload["pull_request"]["body"] = body
        return payload

    def _merge(self, **kw):
        return self._post(self._event("closed", state="closed", merged=True, **kw))

    def _status(self, task):
        task.refresh_from_db()
        return task.status

    def _comment_text(self, task) -> str:
        comments = list(TaskComments.objects.filter(task=task, sender__isnull=True))
        self.assertEqual(len(comments), 1)
        return _text(comments[0].comment_body)

    def test_opening_with_closes_links_the_task_by_a_delivery_row(self):
        self._post(self._event("opened", body="Closes HK-42"))

        row = TaskDelivery.objects.get(task=self.task)
        self.assertEqual(row.pr_url, "https://github.com/owner/repo/pull/42")
        self.assertEqual(row.state, TaskDeliveryState.OPEN)

    def test_closes_in_the_description_closes_the_task_on_merge(self):
        self._merge(body="Closes HK-42")

        self.assertEqual(self._status(self.task), "Closed")
        text = self._comment_text(self.task)
        self.assertIn('its description says "Closes" this task', text)

    def test_closes_in_the_title_closes_the_task_on_merge(self):
        self._merge(title="Speed up search, closes HK-42")

        self.assertEqual(self._status(self.task), "Closed")

    def test_lowercase_and_several_ids(self):
        other = self._task(43)
        self._merge(body="fixes hk-42, HK-43")

        self.assertEqual(self._status(self.task), "Closed")
        self.assertEqual(self._status(other), "Closed")

    def test_part_of_links_but_does_not_close(self):
        self._merge(body="Part of HK-42")

        self.assertEqual(self._status(self.task), "Open")
        self.assertEqual(TaskDelivery.objects.get(task=self.task).state, TaskDeliveryState.MERGED)
        text = self._comment_text(self.task)
        self.assertIn('"Part of"', text)
        self.assertIn("does not close it", text)

    def test_last_part_of_lets_a_branch_id_close_the_task(self):
        self._merge(ref="feature/HK-42-x", body="Second and last part of HK-42")

        self.assertEqual(self._status(self.task), "Closed")

    def test_last_part_of_alone_does_not_link_the_task(self):
        self._merge(body="Last part of HK-42")

        self.assertEqual(self._status(self.task), "Open")
        self.assertFalse(TaskDelivery.objects.filter(task=self.task).exists())

    def test_part_of_overrides_a_branch_id_and_a_manual_link(self):
        self._link(self.task, number=42, repo="repo")  # same PR via a manual row is not our URL
        self._merge(ref="feature/HK-42-x", body="Part of HK-42")

        self.assertEqual(self._status(self.task), "Open")

    def test_part_of_keeps_the_task_open_when_a_delivery_row_names_this_pr(self):
        """MIP-2667: `add_task_delivery` linked the PR itself; "Part of" still wins."""
        record_delivery(
            task=self.task,
            owner="owner",
            repo="repo",
            branch="",
            pr_number=42,
            state=TaskDeliveryState.OPEN,
            source=TaskDeliverySource.MANUAL,
        )

        self._merge(body="Part of HK-42")

        self.assertEqual(self._status(self.task), "Open")
        row = TaskDelivery.objects.get(task=self.task)
        self.assertEqual(row.state, TaskDeliveryState.MERGED)

    def test_part_of_pr_still_open_holds_the_close_of_another_pr(self):
        self._post(self._event("opened", number=50, body="Part of HK-42"))

        self._merge(number=51, body="Closes HK-42")

        self.assertEqual(self._status(self.task), "Open")  # waits for PR 50 like any open PR

    def test_close_keeps_the_assignee_opt_in(self):
        self.user.auto_close_on_pr_merge = False
        self.user.save(update_fields=["auto_close_on_pr_merge"])

        self._merge(body="Closes HK-42")

        self.assertEqual(self._status(self.task), "Open")

    def test_an_id_the_repos_team_cannot_see_is_ignored(self):
        other_team = TeamMaster.objects.create(team_name="Other")
        TeamMembers.objects.create(team=other_team, attendee=self.user2)
        other_project = self._project(other_team, "Platform", "ZZ", owner=self.user2)
        hidden = self._task(5, project=other_project, team=other_team, assignee=self.user2)
        self.user2.auto_close_on_pr_merge = True
        self.user2.save(update_fields=["auto_close_on_pr_merge"])

        self._merge(body="Closes ZZ-5, Part of ZZ-5 and Closes HK-42")

        self.assertEqual(self._status(hidden), "Open")
        self.assertFalse(TaskDelivery.objects.filter(task=hidden).exists())
        self.assertFalse(TaskComments.objects.filter(task=hidden).exists())

    def test_same_display_id_in_another_team_is_not_touched(self):
        other_team = TeamMaster.objects.create(team_name="Other")
        TeamMembers.objects.create(team=other_team, attendee=self.user2)
        other_project = self._project(other_team, "Platform", "HK", owner=self.user2)
        hidden = self._task(42, project=other_project, team=other_team, assignee=self.user2)

        self._merge(body="Closes HK-42")

        self.assertEqual(self._status(hidden), "Open")
        self.assertEqual(self._status(self.task), "Closed")

    def test_unknown_task_number_is_ignored(self):
        res = self._merge(body="Closes HK-9999 and Closes HK-99999999999")

        self.assertEqual(res.json()["updated"], 0)

    def test_editing_the_description_adds_the_link(self):
        self._post(self._event("opened", body="nothing yet"))
        self.assertFalse(TaskDelivery.objects.filter(task=self.task).exists())

        self._post(self._event("edited", body="Closes HK-42"))

        self.assertTrue(TaskDelivery.objects.filter(task=self.task).exists())

    def test_branch_id_still_closes_and_the_comment_names_the_branch(self):
        self._merge(ref="feature/HK-42-x")

        self.assertEqual(self._status(self.task), "Closed")
        self.assertIn("its branch name carries the task id", self._comment_text(self.task))

    def test_branch_and_description_both_named(self):
        self._merge(ref="feature/HK-42-x", body="Closes HK-42")

        text = self._comment_text(self.task)
        self.assertIn("its branch name carries the task id", text)
        self.assertIn('its description says "Closes" this task', text)
        self.assertEqual(TaskComments.objects.filter(task=self.task).count(), 1)
