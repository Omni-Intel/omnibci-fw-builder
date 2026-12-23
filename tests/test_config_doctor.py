import hashlib
import json
import os
import tarfile
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from fw_builder.cli import _inspect_environment, _verify_trust_file
from fw_builder.config import ENVIRONMENTS, image_identity, pool_config, version


class ConfigDoctorTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()

    def test_version_reads_pyproject(self):
        self.assertEqual(version(), "1.0.0")

    def test_environments_have_no_pinned_sha256(self):
        for name, cfg in ENVIRONMENTS.items():
            self.assertNotIn("sha256", cfg, name)
            self.assertIs(cfg["network"], False, name)
            self.assertIsInstance(cfg["probe"], list, name)
            self.assertTrue(cfg["probe"], name)

    @unittest.skipUnless(os.name == "posix", "POSIX ownership and modes")
    def test_image_identity_and_stale_metadata(self):
        images = self.root / "images"
        images.mkdir()
        img = images / "esp-idf_v6.1.1.sif"
        img.write_bytes(b"fake-sif-content")
        os.chmod(img, 0o444)
        st = img.lstat()
        digest = hashlib.sha256(b"fake-sif-content").hexdigest()
        meta = images / ".metadata.json"
        meta_data = {
            "version": 1,
            "images": {
                img.name: {
                    "sha256": digest,
                    "dev": st.st_dev,
                    "ino": st.st_ino,
                    "size": st.st_size,
                    "mtime_ns": st.st_mtime_ns,
                    "ctime_ns": st.st_ctime_ns,
                }
            },
        }
        meta.write_text(json.dumps(meta_data), encoding="utf-8")
        os.chmod(meta, 0o644)
        if os.geteuid() == 0:
            ident = image_identity(img)
            self.assertEqual(ident["sha256"], digest)
            # Tamper size in metadata -> rejected.
            meta_data["images"][img.name]["size"] += 1
            meta.write_text(json.dumps(meta_data), encoding="utf-8")
            with self.assertRaises(ValueError):
                image_identity(img)
        else:
            # Non-root owner rejected on POSIX.
            with self.assertRaises(ValueError):
                image_identity(img)

    @unittest.skipUnless(os.name == "posix", "POSIX links")
    def test_image_identity_rejects_symlink(self):
        images = self.root / "images"
        images.mkdir()
        real = images / "real.sif"
        real.write_bytes(b"data")
        link = images / "link.sif"
        link.symlink_to(real)
        with self.assertRaises(ValueError):
            image_identity(link)

    def test_pool_config_validation(self):
        cfg = self.root / "pool.toml"
        cfg.write_text('prefix = "node-fw"\nslots = 2\n', encoding="utf-8")
        if os.name == "posix" and os.geteuid() == 0:
            self.assertEqual(pool_config(cfg), {"prefix": "node-fw", "slots": 2})
            cfg.write_text('prefix = "node-fw"\nslots = 0\n', encoding="utf-8")
            self.assertEqual(pool_config(cfg), {"prefix": "node-fw", "slots": 0})
            for bad in (
                'prefix = "Bad_Prefix"\nslots = 1\n',
                'prefix = "node-fw"\nslots = 100\n',
                'prefix = "node-fw"\nslots = -1\n',
            ):
                cfg.write_text(bad, encoding="utf-8")
                with self.assertRaises(ValueError):
                    pool_config(cfg)
        elif os.name == "posix":
            with self.assertRaises(ValueError):
                pool_config(cfg)

    def test_verify_trust_file_format(self):
        trust = self.root / "development.toml"
        valid = (
            "\n".join(f'{k} = "{"a" * 64}"' for k in ("stm32", "e73", "dongle")) + "\n"
        )
        trust.write_text(valid, encoding="utf-8")
        if os.name != "posix" or os.geteuid() == 0:
            pins = _verify_trust_file(trust)
            self.assertEqual(set(pins), {"stm32", "e73", "dongle"})
        else:
            with self.assertRaises(ValueError):
                _verify_trust_file(trust)

    def test_env_inspect_includes_image_path_and_sha_when_available(self):
        with patch("fw_builder.cli.image_identity", return_value={"sha256": "d" * 64}):
            info = _inspect_environment("esp-idf-v6.1.1")
        self.assertEqual(info["sha256"], "d" * 64)
        self.assertTrue(info["image_path"].endswith("esp-idf_v6.1.1.sif"))

    def test_release_packager_outputs_pure_text_tarball(self):
        from deploy.package_release import build_release

        repo = Path(__file__).resolve().parents[1]
        out = self.root / "release"
        commit = "1" * 40
        archive_path, sums_path = build_release(repo, out, "v1.0.0", commit)
        self.assertTrue(archive_path.is_file())
        expected_hash = hashlib.sha256(archive_path.read_bytes()).hexdigest()
        self.assertEqual(
            sums_path.read_text(encoding="ascii").strip(),
            f"{expected_hash}  {archive_path.name}",
        )
        with tarfile.open(archive_path, mode="r:gz") as tar:
            names = {m.name: m for m in tar.getmembers()}
            stem = "omnibci-fw-builder-v1.0.0"
            self.assertEqual(tar.extractfile(f"{stem}/VERSION").read(), b"1.0.0\n")
            self.assertEqual(
                tar.extractfile(f"{stem}/REVISION").read(),
                f"{commit}\n".encode("ascii"),
            )
            self.assertEqual(names[f"{stem}/fw-builder"].mode & 0o777, 0o755)
            self.assertEqual(names[f"{stem}/deploy/apply.sh"].mode & 0o777, 0o755)
            self.assertEqual(names[f"{stem}/deploy/hooks/guard.sh"].mode & 0o777, 0o755)
            self.assertFalse(any("/images/" in n for n in names))
