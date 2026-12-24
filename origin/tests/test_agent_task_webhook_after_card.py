"""The agent and MCP task writes register a PR link's GitHub webhook as the app's saves do: after
the chat card and the quota count, on the after-save pool, so no answer waits for GitHub
(MIP-3642).
"""

from __future__ import annotations

from contextlib import contextmanager
from unittest import mock

from origin.models.chat.unified_models import Message
from origin.search_engine.agent.tools.create_task import CREATE_TASK
from origin.search_engine.quota import TASK_CREATE_KEY, get_used_month
from origin.services import after_save
from origin.tests.test_agent_parity_update_task import ParityUpdateBase

REGISTER = "origin.search_engine.agent.tools.task_links.ensure_webhooks_for_links"
LINKS = [{"title": "PR", "url": "https://github.com/acme/site/pull/7"}]


class AgentWebhookAfterCardTests(ParityUpdateBase):
    def create(self, **extra):
        args = {"title": "Ship it", "project_id": self.project.project_id, **extra}
        with self.captureOnCommitCallbacks(execute=True):
            return CREATE_TASK.run(args, self.ctx)

    def update(self, task, **extra):
        with self.captureOnCommitCallbacks(execute=True):
            return self.set(task, **extra)

    @contextmanager
    def github_held(self):
        """The registrations queued for GitHub, held back until the block is left."""
        queued = []
        submit = after_save.submit

        def hold(lane, key, fn, *args):
            if lane == after_save.GITHUB:
                queued.append((fn, args))
            else:
                submit(lane, key, fn, *args)

        with mock.patch.object(after_save, "submit", side_effect=hold):
            yield queued
        for fn, args in queued:
            fn(*args)

    def test_a_create_has_its_card_and_its_count_when_github_is_called(self):
        seen = []

        def written(*args, **kwargs):
            cards = Message.objects.filter(task_id__isnull=False, is_thread_reply=False).count()
            seen.append((cards, get_used_month(str(self.user.id), TASK_CREATE_KEY)))

        with mock.patch(REGISTER, side_effect=written):
            self.create(links=LINKS)

        self.assertEqual(seen, [(1, 1)])

    def test_a_create_does_not_wait_for_github(self):
        with mock.patch(REGISTER) as register:
            with self.github_held() as queued:
                out = self.create(links=LINKS)
                self.assertTrue(out["task_id"])
                register.assert_not_called()

        self.assertEqual(len(queued), 1)
        register.assert_called_once()
        self.assertEqual(register.call_args.args[0].id, self.user.id)
        self.assertEqual([link["url"] for link in register.call_args.args[1]], [LINKS[0]["url"]])
        self.assertEqual(str(register.call_args.kwargs["team_id"]), str(self.team.team_id))

    def test_an_update_does_not_wait_for_github(self):
        task = self.task()

        with mock.patch(REGISTER) as register:
            with self.github_held() as queued:
                out = self.update(task, links=LINKS)
                self.assertIn("links", out["changed_fields"])
                register.assert_not_called()

        self.assertEqual(len(queued), 1)
        register.assert_called_once()

    def test_a_write_without_links_queues_nothing(self):
        with mock.patch(REGISTER) as register:
            with self.github_held() as queued:
                self.create()
                self.update(self.task(), title="Renamed")

        self.assertEqual(queued, [])
        register.assert_not_called()

    def test_a_registration_that_fails_does_not_fail_the_create(self):
        with mock.patch(REGISTER, side_effect=TimeoutError):
            out = self.create(links=LINKS)

        self.assertTrue(out["task_id"])
