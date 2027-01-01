"""The restart of a milestone folder, replayed on invented work (MIP-4215). A measurement, not a
test: no `test_` prefix, so CI never runs it.

    docker/dt.sh <worktree> <suffix> \
        'PUBLIC_API_RATE=100000/min python manage.py test origin.tests.mcp_resume_measure --noinput'

The shape of the session it replays: one folder of 9 milestones, 38 open tasks with long comments,
about 7,000 characters for one `get_task`. Before: the folder's milestones, each milestone's
summary, each open task. After: the folder's milestones (for its id) and one `get_open_work`.
Also prints what the new tool adds to `tools/list`.
"""

from __future__ import annotations

import json

from origin.tests.test_mcp_open_work import OpenWorkBase

WORDS = (
    "The poster proofs were checked against the brand sheet and two colours did not match the "
    "sample the printer sent, so the file goes back with a note and the order waits. "
)


def _words(characters: int) -> str:
    return (WORDS * (characters // len(WORDS) + 1))[:characters]


def _handoff(number: int, day: str) -> str:
    return (
        f"**Hand-off** (agent, invented). {_words(200)}\n\n"
        f"**1. Why it waits:** the printer has not sent proof {number}, and the price on the "
        f"second page is not settled. {_words(120)}\n\n"
        f"**2. Who:** [@Sam](user:00000000-0000-0000-0000-000000000000), then the next session.\n\n"
        f"**3. What:** open the proof, answer the three questions by number, and send the order "
        f"form. {_words(100)}\n\n"
        f"**4. When:** proposed {day}; check again {day}.\n\n"
        f"**5. What happens next:** the order goes out and this closes. {_words(80)}\n\n"
        f"**Not checked:** {_words(200)}"
    )


class MeasureResume(OpenWorkBase):
    def test_replay(self):
        milestones = [self.milestone] + [
            self._milestone(f"Campaign part {n}") for n in range(2, 10)
        ]
        tasks = []
        for number in range(38):
            status = ("Pending", "Open", "WIP", "Blocked")[number % 4]
            task = self._task(
                f"Poster {number}: proofs, price and order for the spring launch",
                status,
                milestone=milestones[number % 9],
                content=None,
            )
            from origin.search_engine.agent.tools.blocknote_md import markdown_to_blocks

            task.content = markdown_to_blocks(_words(1500))
            task.save()
            for _ in range(3):
                self._comment(task, _words(700))
            self._comment(task, _handoff(number, "2031-01-04"))
            if number % 3 == 0:
                self._comment(task, _words(400))
            tasks.append(task)
        for number in range(6):
            self._decision(f"Decision: launch choice {number} (invented)")
        folder = {"project_id": self.project.project_id, "folder": "Launch"}

        def read(name, arguments):
            text, is_error = self._tool_text(self._call(name, arguments))
            self.assertFalse(is_error, text)
            return len(text)

        listed = read("list_milestones", folder)
        summaries = [
            read("get_milestone_summary", {"milestone_id": m.milestone_id}) for m in milestones
        ]
        each = [read("get_task", {"task_id": t.task_id}) for t in tasks]
        after = read("get_open_work", {"folder_id": self.folder.folder_id})

        self.assertNotIn("next_offset", self._open_work(folder_id=self.folder.folder_id))
        listing = self._result(self._rpc("tools/list", url=self._url()))["tools"]
        core = self._result(
            self._rpc("tools/list", url=f"/api/public/v1/mcp/core?team_id={self.team.team_id}")
        )["tools"]
        entry = len(json.dumps(next(t for t in core if t["name"] == "get_open_work")))
        print(
            f"\nbefore: {1 + len(summaries) + len(each)} calls, "
            f"{listed + sum(summaries) + sum(each):,} characters "
            f"(tasks {sum(each):,}, milestones {listed + sum(summaries):,})"
            f"\nafter:  2 calls, {listed + after:,} characters (get_open_work {after:,})"
            f"\ntools/list core: {len(core)} tools, {len(json.dumps(core)):,} characters, "
            f"of which get_open_work {entry:,}"
            f"\ntools/list full: {len(listing)} tools, {len(json.dumps(listing)):,} characters"
        )
