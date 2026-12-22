import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from firmware.build import build, compile_board
from firmware.projects import PROJECTS


class BuildTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.project = PROJECTS["esp32"]
        self.image = self.root / self.project.image
        self.image.write_bytes(b"test")
        self.commit = "c" * 40

    @staticmethod
    def export_fixture(repo, commit, dest):
        dest.mkdir()
        (dest / "VERSION").write_text("0.12.3\n")

    def test_failure_preserves_only_log(self):
        def fail(image, tmp, cache, board, version, log):
            log.write_text("Test failed\n")
            raise RuntimeError("failed")

        with (
            patch("firmware.build.export", self.export_fixture),
            patch("firmware.build.compile_board", fail),
            self.assertRaisesRegex(RuntimeError, "failed"),
        ):
            build(self.project, "v1", self.root, self.commit, self.root, self.root, False)
        self.assertFalse(list(self.root.rglob("dist")))
        self.assertEqual(len(list(self.root.glob("failed/v1/*/*.log"))), 1)
        self.assertFalse(list(self.root.glob("tmp*")))

    def test_ci_requires_matching_commit(self):
        env = {"GITHUB_REPOSITORY": self.project.repository, "GITHUB_SHA": "a" * 40}
        with patch("firmware.build.os.environ", env), self.assertRaisesRegex(ValueError, "mismatch"):
            build(self.project, "v1", self.root, self.commit, self.root, self.root, True)

    @unittest.skipIf(os.name == "nt", "Apptainer uses Linux bind paths")
    def test_build_invocation_is_offline(self):
        with patch("firmware.build.subprocess.Popen") as process:
            process.return_value.__enter__.return_value.wait.return_value = 0
            compile_board(
                self.image, self.root, self.root / "cache", "v1", "1.0.0", self.root / "build.log"
            )
            command = process.call_args.args[0]
            env = process.call_args.kwargs["env"]
            self.assertEqual(set(env), {"PATH", "LANG", "HOME"})
            self.assertIn("--containall", command)
            self.assertIn("--cleanenv", command)
            self.assertIn("--net", command)
            self.assertEqual(command[command.index("--network") + 1], "none")
            self.assertIn(f"{self.root}/src:/src:ro", command)
            self.assertEqual(command[-2:], ["/compile.sh", "v1"])
            self.assertFalse(any("/keys" in str(arg) for arg in command))

    @unittest.skipIf(os.name == "nt", "Apptainer uses Linux bind paths")
    def test_ncs_read_only_keys(self):
        (self.root / "hal/.git").mkdir(parents=True)
        with patch("firmware.build.subprocess.Popen") as process:
            process.return_value.__enter__.return_value.wait.return_value = 0
            compile_board(self.image, self.root, self.root / "cache", "release", "version",
                          self.root / "log", hal=self.root / "hal")
            command = process.call_args.args[0]
            self.assertIn("/opt/omnibci-ci/keys/development:/keys:ro", command)
            self.assertEqual(command[command.index("--network") + 1], "none")
