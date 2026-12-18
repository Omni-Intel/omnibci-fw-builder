import hashlib
import json
import os
import struct
import tempfile
import unittest
from pathlib import Path

from firmware.artifacts import (
    APP_OFFSET,
    PARTITIONS,
    package,
    read_file,
    validate_images,
    verify,
)
from firmware.projects import PROJECTS


def images():
    app = bytearray(288)
    app[0], app[12], app[23] = 0xE9, 5, 1
    struct.pack_into("<I", app, 32, 0xABCD5432)
    app[48:53] = b"V2.00"
    struct.pack_into("32s", app, 80, b"omnibci_esp32c3_v2")
    app.extend(hashlib.sha256(app).digest())
    factory = bytearray(b"\xff" * APP_OFFSET)
    factory[0] = 0xE9
    pos = 0x8000
    for entry in PARTITIONS:
        struct.pack_into("<HBBII16sI", factory, pos, 0x50AA, *entry, 0)
        pos += 32
    factory[pos : pos + 2] = b"\xeb\xeb"
    factory[pos + 16 : pos + 32] = hashlib.md5(factory[0x8000:pos], usedforsecurity=False).digest()
    return factory + app, app


class ArtifactTests(unittest.TestCase):
    def test_esp32_identity_and_layout(self):
        factory, app = images()
        validate_images("v2", "V2.00", factory, app)
        for board, version in [("legacy", "V2.00"), ("v1", "V2.00"), ("v2", "V2.01")]:
            with self.assertRaisesRegex(ValueError, "descriptor"):
                validate_images(board, version, factory, app)
        for position in (0, 0x8000, 0x10000, APP_OFFSET):
            changed = factory.copy()
            changed[position] ^= 1
            with self.assertRaises(ValueError):
                validate_images("v2", "V2.00", changed, app)
        app[-1] ^= 1
        with self.assertRaisesRegex(ValueError, "SHA-256"):
            validate_images("v2", "V2.00", factory, app)

    def test_package_and_corruption(self):
        with tempfile.TemporaryDirectory() as temp:
            build = Path(temp).resolve()
            factory, app = images()
            name = "omnibci_esp32c3_v2"
            (build / "factory.bin").write_bytes(factory)
            (build / f"{name}.bin").write_bytes(app)
            (build / f"{name}.elf").write_bytes(b"\x7fELF")
            (build / "project_description.json").write_text(
                json.dumps(
                    {
                        "project_name": name,
                        "project_version": "V2.00",
                        "git_revision": "v6.1.1",
                        "target": "esp32c3",
                    }
                )
            )
            (build / "config").mkdir()
            (build / "config/sdkconfig.json").write_text(
                json.dumps(
                    {
                        "ESPTOOLPY_FLASHSIZE": "4MB",
                        "BOOTLOADER_APP_ROLLBACK_ENABLE": True,
                    }
                )
            )
            dist = build / "dist"
            package(PROJECTS["esp32-v2"], "v2", "V2.00", build, dist, {"commit": "a" * 40})
            self.assertEqual(verify(dist)["device"], "EEG-8-V2")
            next(dist.glob("*-ota.bin")).write_bytes(b"wrong")
            with self.assertRaisesRegex(ValueError, "SHA-256"):
                verify(dist)

    @unittest.skipIf(os.name == "nt", "Linux symlinks")
    def test_cannot_follow_output_symlinks(self):
        with tempfile.TemporaryDirectory() as temp:
            base = Path(temp).resolve()
            (base / "link").symlink_to("/etc/passwd")
            for name in ["link", "../other", "/etc/passwd"]:
                with self.assertRaises(ValueError):
                    read_file(base, name)
