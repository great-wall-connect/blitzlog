"""The outcome of an autonomous run (issue #250).

`opencode run` exits 0 even when the agent did nothing at all, and
the host read that as a clean run: the final autosave created a branch
at the unchanged base commit, and the instance was terminated as if
the work had been done. Issue #241 is the proof — the agent was
auto-rejected on a permission prompt that nobody could answer, gave
up, and the run "succeeded" with no commit and no PR.

So the run's OUTPUT is what decides whether it succeeded. These
tests execute the block that decides it, against a real git
repository and a stand-in for `gh`, so they measure the behaviour
rather than the shape of the source.
"""

import os
import subprocess
import tempfile
import time
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
ENTRYPOINT = REPO_ROOT / "packages" / "images" / "agent" / "entrypoint.sh"

BEGIN_MARKER = "# --- Did the run deliver anything? ---"
END_MARKER = 'exit "$EXIT"'


def _extract_outcome_block(text: str) -> str:
    """The block that decides whether the run delivered anything.

    It is bounded by its own banner and by the exit it ends with.
    """
    start = text.index(BEGIN_MARKER)
    end = text.index(END_MARKER, start) + len(END_MARKER)
    return text[start:end]


class TestTheAutonomousRunReportsItsOutcome(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.block = _extract_outcome_block(ENTRYPOINT.read_text())

    def _run(
        self,
        *,
        commits=(),
        autosave_commits=(),
        pr=False,
        wip=False,
        branch_from_another_base=False,
    ):
        """Run the outcome block against a repository in a given state.

        Returns the exit code, what the run logged, and what it posted
        on the issue.
        """
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            repo = tmp / "repo"
            repo.mkdir()
            bin_dir = tmp / "bin"
            bin_dir.mkdir()
            log_file = tmp / "run.log"
            comment_file = tmp / "comment.txt"
            pr_marker = tmp / "pr-exists"

            # A stand-in for `gh`: `pr view` answers whether a pull
            # request exists, `issue comment` records what was posted.
            gh = bin_dir / "gh"
            gh.write_text(
                "#!/bin/sh\n"
                'case "$1 $2" in\n'
                '    "pr view")\n'
                f'        [ -f "{pr_marker}" ] && exit 0\n'
                "        exit 1\n"
                "        ;;\n"
                '    "issue comment")\n'
                f'        printf \'%s\\n\' "$*" >> "{comment_file}"\n'
                "        exit 0\n"
                "        ;;\n"
                "esac\n"
                "exit 1\n"
            )
            gh.chmod(0o755)

            def git(*args, date=None):
                env = dict(os.environ)
                if date:
                    env["GIT_AUTHOR_DATE"] = date
                    env["GIT_COMMITTER_DATE"] = date
                subprocess.run(
                    ["git", "-C", str(repo), *args],
                    check=True,
                    capture_output=True,
                    env=env,
                )

            git("init", "-q", ".")
            git("config", "user.email", "agent@example.com")
            git("config", "user.name", "Agent")
            (repo / "README.md").write_text("base\n")
            git("add", "-A")
            # The base commit is old: it is what the agent starts from,
            # not something the agent made.
            git("commit", "-q", "-m", "base", date="2020-01-01T00:00:00Z")
            base = subprocess.run(
                ["git", "-C", str(repo), "rev-parse", "HEAD"],
                check=True,
                capture_output=True,
                text=True,
            ).stdout.strip()

            # The epoch the run started at. Everything the agent commits
            # comes after it.
            epoch = int(time.time())

            for index, message in enumerate(autosave_commits):
                (repo / f"autosave-{index}.txt").write_text("checkpoint\n")
                git("add", "-A")
                git("commit", "-q", "-m", message)

            for index, message in enumerate(commits):
                (repo / f"work-{index}.txt").write_text("work\n")
                git("add", "-A")
                git("commit", "-q", "-m", message)

            if branch_from_another_base:
                # The shape of issue #241: the agent branched off another
                # base, so the branch carries that base's history — and
                # none of it is the agent's work.
                git("branch", "feat/issue-250-work", base)
                git("checkout", "-q", "feat/issue-250-work")

            if wip:
                (repo / "uncommitted.txt").write_text("wip\n")

            if pr:
                pr_marker.write_text("1\n")

            script = "\n".join(
                [
                    "#!/bin/sh",
                    "set -eu",
                    f'cd "{repo}"',
                    'log() { printf \'%s\\n\' "$*" >> "' + str(log_file) + '"; }',
                    f'BASE_COMMIT="{base}"',
                    f'CLONE_EPOCH="{epoch}"',
                    'CURRENT_BRANCH="main"',
                    'WIP=" M uncommitted.txt"' if wip else 'WIP=""',
                    "EXIT=0",
                    'ISSUE_NUMBER="250"',
                    'ISSUE_TAG="250"',
                    self.block,
                ]
            )
            result = subprocess.run(
                ["sh", "-c", script],
                capture_output=True,
                text=True,
                check=False,
                env={**os.environ, "PATH": f"{bin_dir}:{os.environ['PATH']}"},
            )
            return {
                "exit": result.returncode,
                "stderr": result.stderr,
                "log": log_file.read_text() if log_file.exists() else "",
                "comment": comment_file.read_text() if comment_file.exists() else "",
            }

    def test_a_run_that_produced_nothing_is_a_failure(self):
        """The #241 shape: the agent changed nothing and opened no PR.

        The run must not look like a success — the exit code says so,
        the log names the reason, and the issue says so too.
        """
        result = self._run()
        self.assertEqual(
            result["exit"],
            1,
            f"a run that delivered nothing must not exit 0: {result['log']}",
        )
        self.assertIn("no commit", result["log"])
        self.assertIn("no PR", result["log"])
        self.assertIn("failed", result["comment"])

    def test_the_reason_is_named_on_the_issue(self):
        """The operator looks at the issue, not at the run log."""
        result = self._run()
        self.assertIn("no commit", result["comment"])
        self.assertIn("no PR", result["comment"])
        self.assertIn("250", result["comment"])

    def test_the_autosave_checkpoint_is_not_the_agents_output(self):
        """The autosave commits what the agent left uncommitted.

        That commit carries the agent's work without being its
        output — counting it would turn "the agent did nothing" into
        "the agent committed something" and hide the failure.
        """
        result = self._run(autosave_commits=["autosave: periodic checkpoint"])
        self.assertEqual(result["exit"], 1, result["log"])

    def test_a_branch_off_another_base_is_not_a_commit(self):
        """The agent may branch off a base it inherited.

        Those commits are older than the run and are not the agent's
        output, so a run that branched and then did nothing is still a
        failed run.
        """
        result = self._run(branch_from_another_base=True)
        self.assertEqual(result["exit"], 1, result["log"])

    def test_a_run_that_committed_is_not_a_failure(self):
        """The issue's bar for a failed run is "no commit AND no PR"."""
        result = self._run(commits=["feat: the work"])
        self.assertEqual(result["exit"], 0, result["log"])

    def test_a_run_that_opened_a_pr_is_not_a_failure(self):
        result = self._run(pr=True)
        self.assertEqual(result["exit"], 0, result["log"])

    def test_a_run_that_committed_and_opened_a_pr_is_not_a_failure(self):
        result = self._run(commits=["feat: the work"], pr=True)
        self.assertEqual(result["exit"], 0, result["log"])

    def test_commits_without_a_pr_are_reported_but_are_not_a_failure(self):
        """The work exists but nothing was proposed for review.

        That is not the issue's bar for a failed run, but it is not a
        clean success either, so the operator has to see it.
        """
        result = self._run(commits=["feat: the work"])
        self.assertEqual(result["exit"], 0, result["log"])
        self.assertIn("WARN", result["log"])
        self.assertIn("no PR", result["log"])

    def test_the_preserved_work_is_named_in_the_reason(self):
        """An agent that left work behind is told where it went."""
        result = self._run(wip=True)
        self.assertEqual(result["exit"], 1, result["log"])
        self.assertIn("autosave/issue-250", result["log"])


if __name__ == "__main__":
    unittest.main()
