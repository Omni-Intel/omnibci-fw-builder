import hashlib
import io
import json
import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from firmware.build import build
from firmware.ci import gate
from firmware.ncs import COMPONENTS, VARIANTS, verify_release
from firmware.projects import PROJECTS
from firmware.publish import receive


PROJECT = PROJECTS["stm32"]
TAG = "stm32-v32.10.5_e73-v0.9.1_dongle-v0.3.1"
SHA = "a" * 40


def source(repo, commit, dest):
    dest.mkdir()
    (dest / "NCS_VERSION").write_text("v3.4.1\n")
    for folder, (major, minor, patchlevel) in zip(
        ("stm32", "e73_dual", "dongle_esb"), ((32, 10, 5), (0, 9, 1), (0, 3, 1))
    ):
        (dest / folder).mkdir()
        (dest / folder / "VERSION").write_text(
            f"VERSION_MAJOR = {major}\nVERSION_MINOR = {minor}\nPATCHLEVEL = {patchlevel}\n"
        )


class NcsTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()

    def test_release_tag(self):
        def snapshot(project, commit, dest, token):
            source(None, commit, dest)

        for obj, run in [(None, True), (SHA, False), ("b" * 40, True)]:
            ref = None if not obj else json.dumps({
                "ref": "refs/tags/" + TAG, "object": {"type": "commit", "sha": obj}
            })
            with patch.dict(os.environ, OMNI_GITHUB_TOKEN="fixture"), patch(
                "firmware.ci.snapshot", snapshot
            ), patch("firmware.github.request", return_value=ref) as api:
                self.assertEqual(gate(PROJECT, None, "push", "branch", SHA), run)
                self.assertTrue(api.call_args.args[1].endswith("/git/ref/tags/" + TAG))
        for event, ref_type in (("push", "tag"), ("pull_request", "branch"), ("workflow_dispatch", "branch")):
            self.assertTrue(gate(PROJECT, None, event, ref_type, SHA))

    def test_version_guard(self):
        src = self.root / "src"
        source(None, SHA, src)

        def read(name):
            return (src / name).read_text()

        self.assertEqual(PROJECT.version(read), TAG)
        (src / "NCS_VERSION").write_text("v3.5.0")
        with self.assertRaises(ValueError):
            PROJECT.version(read)
        (src / "NCS_VERSION").write_text("v3.4.1")
        (src / "e73_dual/VERSION").write_text("VERSION_MAJOR = 4")
        with self.assertRaises(ValueError):
            PROJECT.version(read)

    def test_no_publication_on_success_or_failure(self):
        state = self.root / "jobs"
        (self.root / PROJECT.image).touch()
        for fail in (False, True):
            def compile_test(image, tmp, cache, board, version, log, *, hal):
                self.assertTrue(cache.is_relative_to(tmp))
                self.assertEqual(version, TAG)
                (tmp / "test.bin").touch()
                if fail:
                    raise RuntimeError("compile failed")

            with patch("firmware.build.export", source), patch("firmware.build.compile_board", compile_test), \
                    patch("firmware.build.publish") as publish:
                args = (PROJECT, "release", self.root, SHA, state, self.root, False)
                if fail:
                    with self.assertRaises(RuntimeError):
                        build(*args)
                else:
                    self.assertIsNone(build(*args))
                publish.assert_not_called()
            self.assertFalse(list(state.iterdir()))
        header = ["stm32", "release", SHA, "1-1", [["build.log", 0]]]
        with self.assertRaisesRegex(ValueError, "Test-signed"):
            receive(io.BytesIO(json.dumps(header).encode() + b"\n"), self.root)

    def test_matrix_verification(self):
        keys = {part: self.root / (part + ".pem") for part in COMPONENTS}
        manifest = dict(firmwareVersion="32.10.5", e73FirmwareVersion="0.9.1", dongleFirmwareVersion="0.3.1",
                        production=False, ncsVersion="v3.4.1", defaultVariant=VARIANTS[0], variants={})
        for name in VARIANTS:
            info = dict(batterySense=True, statusLog=name == VARIANTS[1], targets={}, updates={})
            manifest["variants"][name] = info
            for part in COMPONENTS:
                for group, suffix in (("targets", ".hex"), ("updates", ".bin")):
                    folder = self.root / part / name if part == "stm32" else self.root / part
                    folder.mkdir(parents=True, exist_ok=True)
                    path = folder / ("image" + suffix)
                    path.write_bytes(b"test")
                    info[group][part] = dict(file=path.relative_to(self.root).as_posix(), bytes=4,
                                             sha256=hashlib.sha256(b"test").hexdigest())
        dest = self.root / "manifest.json"
        dest.write_text(json.dumps(manifest))
        with patch("firmware.ncs.subprocess.run") as run:
            verify_release(self.root, TAG, keys)
            self.assertCountEqual([c.args[0][-2] for c in run.call_args_list],
                                  [*keys.values(), keys["stm32"]])
            self.assertTrue(all(c.kwargs["check"] for c in run.call_args_list))
            run.side_effect = subprocess.CalledProcessError(1, "verify")
            with self.assertRaises(subprocess.CalledProcessError):
                verify_release(self.root, TAG, keys)
            run.side_effect = None
            path.write_bytes(b"bad!")
            with self.assertRaisesRegex(ValueError, "checksum"):
                verify_release(self.root, TAG, keys)
            path.write_bytes(b"test")
            info["updates"]["stm32"]["file"] = "../wrong.bin"
            dest.write_text(json.dumps(manifest))
            with self.assertRaisesRegex(ValueError, "Invalid firmware"):
                verify_release(self.root, TAG, keys)
