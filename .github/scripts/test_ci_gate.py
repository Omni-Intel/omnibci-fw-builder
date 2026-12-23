import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from ci_gate import should_run

GATE = Path(__file__).resolve().with_name("ci_gate.py")


class GateTests(unittest.TestCase):
    def test_only_matching_version_on_branch_commit_skips(self):
        def git(*args):
            return subprocess.check_output(["git", *args], text=True).strip()

        with (
            tempfile.TemporaryDirectory() as tmp,
            patch.dict(
                os.environ,
                {
                    "GIT_CONFIG_GLOBAL": os.devnull,
                    "GIT_CONFIG_NOSYSTEM": "1",
                    "GIT_AUTHOR_NAME": "CI fixture",
                    "GIT_AUTHOR_EMAIL": "ci@example.invalid",
                    "GIT_COMMITTER_NAME": "CI fixture",
                    "GIT_COMMITTER_EMAIL": "ci@example.invalid",
                },
            ),
        ):
            original = Path.cwd()
            try:
                os.chdir(tmp)
                git("init", "-q")
                Path("pyproject.toml").write_text('[project]\nversion = "1.2.3"\n')
                git("add", "pyproject.toml")
                git("commit", "-qm", "first")
                other = git("rev-parse", "HEAD")
                git("commit", "--allow-empty", "-qm", "second")
                head = git("rev-parse", "HEAD")
                self.assertTrue(should_run("push", "branch", head))
                git("tag", "v1.2.4", head)
                self.assertTrue(should_run("push", "branch", head))
                git("tag", "v1.2.3", other)
                self.assertTrue(should_run("push", "branch", head))
                git("tag", "-f", "v1.2.3", head)
                self.assertFalse(should_run("push", "branch", head))
                git("tag", "-fa", "v1.2.3", "-m", "annotated", head)
                self.assertFalse(should_run("push", "branch", head))
                env = dict(
                    os.environ,
                    GITHUB_EVENT_NAME="push",
                    GITHUB_REF_TYPE="branch",
                    GITHUB_SHA=head,
                    GITHUB_OUTPUT="gate.out",
                )
                subprocess.run(["python3", str(GATE)], env=env, check=True)
                self.assertEqual(
                    Path("gate.out").read_text().strip(), "should_run=false"
                )
                for event, ref in (
                    ("push", "tag"),
                    ("pull_request", "branch"),
                    ("workflow_dispatch", "branch"),
                ):
                    self.assertTrue(should_run(event, ref, head))
            finally:
                os.chdir(original)
