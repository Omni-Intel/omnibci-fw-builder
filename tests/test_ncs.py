import hashlib
import io
import json
import os
import shutil
import struct
import subprocess
import tempfile
import tarfile
import lzma
import unittest
from pathlib import Path
from unittest.mock import patch

from firmware.build import build
from firmware.ci import gate
from firmware.ncs import COMPONENTS, FINGERPRINTS, VARIANTS, verify_release
from firmware.ncs_bundle import unpack, verify_update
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

    def test_fail_closed_without_verified_artifacts(self):
        state = self.root / "jobs"
        (self.root / PROJECT.image).touch()

        def compile_test(image, tmp, cache, board, version, log, *, hal):
            self.assertTrue(cache.is_relative_to(tmp))
            self.assertEqual(version, TAG)
            log.write_bytes(b"untrusted data")
            (tmp / "build").mkdir()
            (tmp / "build/secret.pem").touch()

        with patch("firmware.build.export", source), patch("firmware.build.compile_board", compile_test), \
                patch("firmware.build.publish") as publish:
            with self.assertRaises(FileNotFoundError):
                build(PROJECT, "release", self.root, SHA, state, self.root, False)
            publish.assert_not_called()
        self.assertFalse([p for p in state.rglob("*") if p.is_file()])
        header = ["stm32", "release", SHA, "1-1", [["build.log", 0]]]
        with self.assertRaisesRegex(ValueError, "Invalid archive contents"):
            receive(io.BytesIO(json.dumps(header).encode() + b"\n"), self.root)

    def test_archive_allowlist(self):
        def fixture(names, payload=b"image"):
            raw = io.BytesIO()
            with tarfile.open(fileobj=raw, mode="w") as archive:
                for name in names:
                    info = tarfile.TarInfo("root/" + name)
                    info.size = len(payload)
                    archive.addfile(info, io.BytesIO(payload))
            return lzma.compress(raw.getvalue())

        valid = fixture(["app"])
        self.assertEqual(unpack(valid, "root", {"app"}), {"app": b"image"})
        for data in (valid + b"extra", fixture(["app", "key.pem"]), fixture(["../app"]),
                     fixture(["app", "app"]), fixture(["app"], b"-----BEGIN PRIVATE KEY-----")):
            with self.assertRaises(ValueError):
                unpack(data, "root", {"app"})

    @unittest.skipUnless(shutil.which("openssl"), "OpenSSL required for signature tests")
    def test_verify_pinned_development_signature(self):
        key = self.root / "fixture.pem"
        subprocess.run(["openssl", "genpkey", "-algorithm", "EC", "-pkeyopt", "ec_paramgen_curve:P-256",
                        "-out", key], check=True)
        public = subprocess.check_output(["openssl", "pkey", "-in", key, "-pubout", "-outform", "DER"])
        fingerprint = hashlib.sha256(public).digest()
        header = bytearray(1024)
        struct.pack_into("<IIHHIIBBH", header, 0, 0x96f3b83d, 0, 1024, 0, 4, 0, 32, 10, 5)
        payload = bytes(header) + b"data"
        signature = subprocess.check_output(["openssl", "dgst", "-sha256", "-sign", key], input=payload)
        tlv = (struct.pack("<HHHH", 0x6907, 80 + len(signature), 0x10, 32) + hashlib.sha256(payload).digest()
               + struct.pack("<HH", 1, 32) + fingerprint + struct.pack("<HH", 0x22, len(signature)) + signature)
        image = payload + tlv
        with self.assertRaises(ValueError):
            verify_update(image, "stm32", "32.10.5", public)
        with patch.dict(FINGERPRINTS, stm32=fingerprint.hex()):
            verify_update(image, "stm32", "32.10.5", public)
            for offset in (20, 1024, -1):
                bad = bytearray(image)
                bad[offset] ^= 1
                with self.assertRaises(ValueError):
                    verify_update(bytes(bad), "stm32", "32.10.5", public)

    def test_invalid_image(self):
        with self.assertRaisesRegex(ValueError, "header"):
            verify_update(b"test", "stm32", "1.0.0", b"")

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
