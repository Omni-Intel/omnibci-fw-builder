import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from firmware.ci import allowed_event, gate
from firmware.projects import PROJECTS, export, resolve


class GateTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.repo = Path(temp.name)
        self.project = PROJECTS["esp32"]
        self.git("init", "-q")
        (self.repo / "VERSION").write_text("1.2.3\n")
        self.git("add", "VERSION")
        self.commit()

    def git(self, *args):
        subprocess.run(
            [
                "git",
                "-c",
                "user.name=Fixture",
                "-c",
                "user.email=fixture@example.invalid",
                "-c",
                "commit.gpgsign=false",
                "-c",
                "tag.gpgsign=false",
                *args,
            ],
            check=True,
            cwd=self.repo,
            stdout=subprocess.PIPE,
        )

    def commit(self):
        self.git("commit", "-qm", "Fixture revision")
        self.sha = resolve(self.repo, "HEAD")

    def should_run(self):
        return gate(self.project, self.repo, "push", "branch", self.sha)

    def test_untagged_and_unrelated_tags(self):
        self.assertTrue(self.should_run())
        self.git("tag", "unrelated")
        self.git("tag", "v1.2.4")
        self.assertTrue(self.should_run())

    def test_lightweight_tag_and_tag_elsewhere(self):
        self.git("tag", "v1.2.3")
        self.assertFalse(self.should_run())
        (self.repo / "readme").write_text("more code")
        self.git("add", "readme")
        self.commit()
        self.assertTrue(self.should_run())

    def test_annotated_tag(self):
        self.git("tag", "-a", "v1.2.3", "-m", "Annotated fixture")
        self.assertFalse(self.should_run())

    def test_tag_pr_and_manual_never_query_git(self):
        with patch("firmware.ci.git", side_effect=AssertionError):
            for event, kind in [
                ("push", "tag"),
                ("pull_request", "branch"),
                ("workflow_dispatch", "branch"),
            ]:
                self.assertTrue(gate(self.project, self.repo, event, kind, self.sha))

    def test_v2_consistency_and_tag_normalization(self):
        self.project = PROJECTS["esp32-v2"]
        (self.repo / "VERSION").write_text("V2.00\n")
        (self.repo / "main").mkdir()
        header = self.repo / "main/board_config.h"
        header.write_text('#define OMNIBCI_FIRMWARE_VERSION "V2.01"\n')
        self.git("add", ".")
        self.commit()
        with self.assertRaisesRegex(ValueError, "disagree"):
            self.should_run()
        header.write_text('#define OMNIBCI_FIRMWARE_VERSION "V2.00"\n')
        self.git("add", ".")
        self.commit()
        self.git("tag", "v2.00")
        self.assertFalse(self.should_run())

    def test_export_ignores_dirty_files(self):
        (self.repo / "VERSION").write_text("changed")
        (self.repo / "untracked").touch()
        dest = self.repo / "export"
        export(self.repo, self.sha, dest)
        self.assertEqual((dest / "VERSION").read_text(), "1.2.3\n")
        self.assertFalse((dest / "untracked").exists())
        self.assertFalse((dest / ".git").exists())

    @unittest.skipIf(os.name == "nt", "Linux symlinks")
    def test_symlink_rejected(self):
        (self.repo / "bad").symlink_to("/etc/passwd")
        self.git("add", "bad")
        self.commit()
        with self.assertRaisesRegex(ValueError, "Unsupported"):
            export(self.repo, self.sha, self.repo / "export")


class GuardTests(unittest.TestCase):
    def test_event_policy(self):
        project = PROJECTS["esp32"]
        repo = {"private": True, "full_name": project.repository, "id": project.repository_id}
        payload = {"repository": repo, "pull_request": {"head": {"repo": {"id": project.repository_id}}}}
        for event in ("push", "pull_request", "workflow_dispatch"):
            self.assertTrue(allowed_event(project, event, payload))
        self.assertFalse(allowed_event(project, "pull_request_target", payload))
        self.assertFalse(allowed_event(PROJECTS["esp32-v2"], "push", payload))
        payload["pull_request"]["head"]["repo"]["id"] = 2
        self.assertFalse(allowed_event(project, "pull_request", payload))
        repo["id"] = 123
        self.assertFalse(allowed_event(project, "push", payload))
        repo["id"] = project.repository_id
        repo["private"] = False
        self.assertFalse(allowed_event(project, "push", payload))

    def test_board_matrix(self):
        self.assertEqual(PROJECTS["esp32"].select("all"), ["legacy", "v1"])
        self.assertEqual(PROJECTS["esp32-v2"].select("all"), ["v2"])
        with self.assertRaises(ValueError):
            PROJECTS["esp32"].select("v2")
