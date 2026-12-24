"""The weekly job that makes the scam-link list again (MIP-3689).

`scripts/propose_scam_links.sh` is run on a real git repo with a fake `gh`. The workflow is read as
text: a permission or a condition lost there would widen what the job may do without any test
failing. The command it runs is tested in `test_content_filter`.
"""

import json
import os
import re
import shutil
import subprocess
import tempfile
import textwrap
from pathlib import Path
from unittest import TestCase, skipUnless

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "scripts" / "propose_scam_links.sh"
WORKFLOW = ROOT / ".github" / "workflows" / "scam-links.yml"
DATA = "origin/services/content_filter/data"
BRANCH = "automation/scam-links"


def git(cwd, *args) -> str:
    done = subprocess.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@example.invalid", *args],
        cwd=cwd,
        check=True,
        capture_output=True,
    )
    return done.stdout.decode().strip()


def write_list(folder: Path, records: bytes, entries: int, made="2026-01-05"):
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "scam_links.bin").write_bytes(records)
    (folder / "scam_links.json").write_text(json.dumps({"made": made, "entries": entries}))


@skipUnless(shutil.which("git") and shutil.which("jq"), "needs git and jq (CI has them)")
class ProposeTests(TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.tmp = Path(self._tmp.name)
        self.origin = self.tmp / "origin.git"
        subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(self.origin)], check=True)
        seed = self.tmp / "seed"
        git(self.tmp, "clone", "-q", str(self.origin), str(seed))
        write_list(seed / DATA, b"first!", 1)
        git(seed, "add", "-A")
        git(seed, "commit", "-qm", "base")
        git(seed, "push", "-q", "origin", "HEAD:main")
        self.seed = seed
        self.pulls([])

    def pulls(self, pulls, refuses=False):
        """A `gh` on PATH: `pr list` answers `pulls` through the script's own jq filter, and every
        other call is recorded (and `pr create` fails when GitHub `refuses`)."""
        (self.tmp / "pulls.json").write_text(json.dumps(pulls))
        (self.tmp / "gh.log").write_text("")
        fake = self.tmp / "gh"
        fake.write_text(
            textwrap.dedent(
                f"""\
                #!/usr/bin/env bash
                if [ "$1 $2" = "pr list" ]; then
                  while [ "$1" != "--jq" ]; do shift; done
                  jq -r "$2" "{self.tmp}/pulls.json"; exit 0
                fi
                printf '%s\\0' "$*" >> "{self.tmp}/gh.log"
                [ "$1 $2" = "pr create" ] && exit {int(refuses)}
                exit 0
                """
            )
        )
        fake.chmod(0o755)

    def calls(self) -> list[str]:
        return [call for call in (self.tmp / "gh.log").read_text().split("\0") if call]

    def propose(self, records: bytes, entries: int):
        """One run of the job: a fresh checkout of `main`, and the list the command made."""
        checkout = self.tmp / "checkout"
        shutil.rmtree(checkout, ignore_errors=True)
        git(self.tmp, "clone", "-q", str(self.origin), str(checkout))
        write_list(self.tmp / "new", records, entries, made="2026-01-12")
        return subprocess.run(
            ["bash", str(SCRIPT), str(self.tmp / "new")],
            cwd=checkout,
            env={
                **os.environ,
                "PATH": f"{self.tmp}:{os.environ['PATH']}",
                "GITHUB_REPOSITORY": "genos-tech/genos-api",
                "GITHUB_SERVER_URL": "https://github.com",
                "GITHUB_RUN_ID": "42",
            },
            capture_output=True,
            text=True,
        )

    def ref(self, name: str) -> str:
        return git(self.origin, "for-each-ref", "--format=%(objectname)", f"refs/heads/{name}")

    def test_the_same_list_opens_nothing(self):
        done = self.propose(b"first!", 1)
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual(self.ref(BRANCH), "")
        self.assertEqual(self.calls(), [])

    def test_a_new_list_is_one_commit_on_main_in_a_new_pull_request(self):
        main = self.ref("main")
        done = self.propose(b"second", 1)
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual(self.ref("main"), main)
        self.assertEqual(git(self.origin, "rev-parse", f"{BRANCH}^"), main)
        self.assertEqual(
            git(self.origin, "diff", "--name-only", "main", BRANCH).split(),
            [f"{DATA}/scam_links.bin", f"{DATA}/scam_links.json"],
        )
        (call,) = self.calls()
        self.assertTrue(call.startswith(f"pr create --base main --head {BRANCH} --title "), call)
        self.assertIn("Scam-link list of 2026-01-12: 1 entries", call)
        self.assertIn("actions/runs/42", call)
        self.assertIn("Approve workflows to run", call)

    def test_an_open_pull_request_with_this_list_is_left_alone(self):
        self.propose(b"second", 1)
        branch = self.ref(BRANCH)
        self.pulls([{"number": 7, "isCrossRepository": False}])
        done = self.propose(b"second", 1)
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertIn("#7 already has this list", done.stdout)
        self.assertEqual(self.ref(BRANCH), branch)
        self.assertEqual(self.calls(), [])

    def test_an_open_pull_request_gets_the_newer_list(self):
        self.propose(b"second", 1)
        self.pulls([{"number": 7, "isCrossRepository": False}])
        done = self.propose(b"third!", 1)
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual(git(self.origin, "show", f"{BRANCH}:{DATA}/scam_links.bin"), "third!")
        self.assertEqual(git(self.origin, "rev-parse", f"{BRANCH}^"), self.ref("main"))
        (call,) = self.calls()
        self.assertIn("-X PATCH repos/genos-tech/genos-api/pulls/7", call)

    def test_a_forks_pull_request_is_not_taken_for_ours(self):
        self.pulls([{"number": 8, "isCrossRepository": True}])
        done = self.propose(b"second", 1)
        self.assertEqual(done.returncode, 0, done.stderr)
        (call,) = self.calls()
        self.assertTrue(call.startswith("pr create "), call)

    def test_a_refused_pull_request_fails_and_says_which_setting(self):
        self.pulls([], refuses=True)
        done = self.propose(b"second", 1)
        self.assertEqual(done.returncode, 1)
        self.assertIn("Allow GitHub Actions to create and approve pull requests", done.stdout)


class WorkflowTests(TestCase):
    def setUp(self):
        self.text = WORKFLOW.read_text()
        self.make, self.propose = self.text.split("\njobs:\n")[1].split("\n  propose:\n")

    def test_it_runs_weekly_and_by_hand(self):
        self.assertIn('- cron: "37 4 * * 1"', self.text)
        self.assertIn("\n  workflow_dispatch:\n", self.text)

    def test_only_the_job_that_opens_the_pull_request_may_write(self):
        self.assertIn("\npermissions:\n  contents: read\n", self.text)
        self.assertNotIn(": write", self.make)
        self.assertEqual(
            re.findall(r"^\s+([a-z-]+): write", self.propose, re.MULTILINE),
            ["contents", "pull-requests"],
        )
        self.assertNotIn("secrets.", self.text)

    def test_the_job_that_reads_the_sources_keeps_no_token(self):
        self.assertIn("persist-credentials: false", self.make)
        self.assertNotIn("github.token", self.make)

    def test_a_pull_request_never_opens_one(self):
        self.assertIn("github.event_name != 'pull_request'", self.propose)
        self.assertIn("github.ref == 'refs/heads/main'", self.propose)
        self.assertNotIn("pull_request_target", self.text)

    def test_every_action_is_pinned_to_a_commit(self):
        uses = re.findall(r"uses: (\S+)", self.text)
        self.assertTrue(uses)
        for use in uses:
            self.assertRegex(use, r"@[0-9a-f]{40}\Z")

    def test_nothing_merges(self):
        for text in (self.text, SCRIPT.read_text()):
            self.assertNotRegex(text, r"gh pr merge|--auto\b|/merge\b|git merge")
