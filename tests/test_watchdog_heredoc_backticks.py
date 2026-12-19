"""Regression: an unquoted heredoc body must not contain backticks.

`cat > /etc/blitzlog.env <<ENVEOF` (no quotes on the delimiter) makes
bash expand the body like a double-quoted string — which includes
command substitution, so a backticked span is EXECUTED. Two comment
lines in the AWS watchdog's env-file heredoc carried code spans:

    # provider's `options.baseURL` together with a `models` map.
    # `git config --global user.{name,email}` so agent commits

Every instance boot therefore ran `options.baseURL` and `models` as
commands (the two `command not found` lines in the 2026-12-19 run's
bootstrap log) and ran `git config --global user.{name,email}` on the
HOST, as root, trying to write a bogus key into /root/.gitconfig.

This test scans every shell script in the repo and fails on a backtick
inside an unquoted heredoc body. A quoted delimiter (`<<'EOF'`) is fine
— the body is then literal.
"""

import re
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]

# Directories that hold no runtime shell scripts (vendored / generated).
SKIP_DIRS = {".git", ".terraform", "build", "node_modules", "__pycache__"}

# `<<DELIM` / `<<-DELIM`, unquoted only. `<<'DELIM'` and `<<"DELIM"`
# make the body literal, so a backtick there is inert.
HEREDOC_START = re.compile(r"<<-?\s*([A-Za-z_][A-Za-z0-9_]*)\s*$")


def _shell_scripts():
    for path in sorted(REPO_ROOT.rglob("*.sh")):
        if any(part in SKIP_DIRS for part in path.parts):
            continue
        yield path


def _unquoted_heredoc_backticks(path):
    """Return [(lineno, line)] for backticks inside unquoted heredocs."""
    lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
    hits = []
    index = 0
    while index < len(lines):
        line = lines[index]
        stripped = line.strip()
        # A commented-out heredoc start is not one.
        if not stripped.startswith("#"):
            match = HEREDOC_START.search(line)
            if match and "<<" in line and not re.search(r"<<-?\s*[\"']", line):
                delimiter = match.group(1)
                body_start = index + 1
                cursor = body_start
                while cursor < len(lines):
                    candidate = lines[cursor].strip()
                    # A heredoc that lives inside a double-quoted string
                    # (an `ssh "cat > f <<EOF ... EOF"` block) ends on a
                    # line that carries the closing quote.
                    if candidate in (delimiter, f'{delimiter}"', f"{delimiter}'"):
                        break
                    if "`" in lines[cursor]:
                        hits.append((cursor + 1, lines[cursor].strip()))
                    cursor += 1
                index = cursor
        index += 1
    return hits


class TestNoBackticksInUnquotedHeredocs(unittest.TestCase):
    def test_no_shell_script_executes_a_comment(self):
        problems = []
        for path in _shell_scripts():
            for lineno, text in _unquoted_heredoc_backticks(path):
                rel = path.relative_to(REPO_ROOT)
                problems.append(f"  {rel}:{lineno}: {text}")
        self.assertFalse(
            problems,
            "backticks inside an UNQUOTED heredoc body are executed by "
            "bash. Rewrite the span as plain prose (or quote the "
            "delimiter if the body should be literal):\n" + "\n".join(problems),
        )

    def test_the_scanner_catches_a_backtick(self):
        """Guard the guard: a scanner that finds nothing would make the
        test above vacuous."""
        sample = (
            "cat > /tmp/out <<ENVEOF\n"
            "# the provider's `baseURL`\n"
            "MODE=1\n"
            "ENVEOF\n"
        )
        tmp = REPO_ROOT / "tests" / "_tmp_backtick_probe.sh"
        try:
            tmp.write_text(sample, encoding="utf-8")
            self.assertEqual(
                [lineno for lineno, _ in _unquoted_heredoc_backticks(tmp)],
                [2],
            )
        finally:
            tmp.unlink(missing_ok=True)

    def test_a_quoted_delimiter_is_inert(self):
        sample = "cat > /tmp/out <<'ENVEOF'\n# `baseURL`\nENVEOF\n"
        tmp = REPO_ROOT / "tests" / "_tmp_backtick_probe.sh"
        try:
            tmp.write_text(sample, encoding="utf-8")
            self.assertEqual(_unquoted_heredoc_backticks(tmp), [])
        finally:
            tmp.unlink(missing_ok=True)


if __name__ == "__main__":
    unittest.main()
