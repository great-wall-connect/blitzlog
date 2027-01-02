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
        fetched_commit=False,
    ):
        """Run the outcome block against a repository in a given state.

        Returns the exit code, what the run logged, and what it posted
        on the issue.
        """
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            repo = tmp / "repo"
            origin = tmp / "origin.git"
            seed = tmp / "seed"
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

            def run_git(where, *args, date=None):
                env = dict(os.environ)
                if date:
                    env["GIT_AUTHOR_DATE"] = date
                    env["GIT_COMMITTER_DATE"] = date
                subprocess.run(
                    ["git", "-C", str(where), *args],
                    check=True,
                    capture_output=True,
                    env=env,
                )

            def git(*args, date=None):
                run_git(repo, *args, date=date)

            # The container CLONES the repository, and that is what the
            # agent's own commits have to be told apart from: a clone's
            # reflog records the clone, not a commit. A base commit
            # built in place would be a local commit, and the agent
            # would be credited with work it never did.
            run_git(tmp, "init", "-q", "--bare", str(origin))
            seed.mkdir()
            run_git(seed, "init", "-q", ".")
            run_git(seed, "config", "user.email", "upstream@example.com")
            run_git(seed, "config", "user.name", "Upstream")
            (seed / "README.md").write_text("base\n")
            run_git(seed, "add", "-A")
            # The upstream commit is recent, exactly as a real one is:
            # a count that keys on a timestamp would pick it up.
            run_git(seed, "commit", "-q", "-m", "base")
            run_git(seed, "remote", "add", "origin", str(origin))
            run_git(seed, "push", "-q", "-u", "origin", "HEAD")
            subprocess.run(
                ["git", "clone", "-q", str(origin), str(repo)],
                check=True,
                capture_output=True,
            )
            git("config", "user.email", "agent@example.com")
            git("config", "user.name", "Agent")
            base = subprocess.run(
                ["git", "-C", str(repo), "rev-parse", "HEAD"],
                check=True,
                capture_output=True,
                text=True,
            ).stdout.strip()

            if fetched_commit:
                # Someone else pushes while the run is going, and the
                # agent fetches it. That commit is NOT the agent's —
                # it was never committed here — and a count that keys
                # on a timestamp would claim it was.
                (seed / "upstream.txt").write_text("someone else's work\n")
                run_git(seed, "add", "-A")
                run_git(seed, "commit", "-q", "-m", "feat: someone else's commit")
                run_git(seed, "push", "-q", "origin", "HEAD")
                git("fetch", "-q", "origin")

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

    def test_a_commit_fetched_during_the_run_is_not_the_agents(self):
        """Someone else's work must not pass for the agent's.

        The container clones the repository, and the agent may fetch
        while it works — a commit pushed to origin during the run
        arrives with a fresh timestamp. It is not the agent's commit
        (it was never committed here), so counting it would make a
        run that did nothing look like a run that committed
        something — and the silent success this measures would stay
        silent.
        """
        result = self._run(fetched_commit=True)
        self.assertEqual(
            result["exit"],
            1,
            f"a fetched commit must not count as the agent's: {result['log']}",
        )
        self.assertIn("no commit", result["log"])

    def test_the_cloned_history_is_not_the_agents(self):
        """The base commit the clone brought is not the agent's work
        either — and it carries the upstream's own timestamp."""
        result = self._run()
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
