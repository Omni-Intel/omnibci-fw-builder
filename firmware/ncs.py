"""Trusted NCS test build entry point. Runs only inside the offline SIF."""

import hashlib
import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path

SDK = Path("/opt/ncs/v3.4.1")
HAL = "/extra/hal_stm32"
IMGTOOL = SDK / "bootloader/mcuboot/scripts/imgtool.py"
VARIANTS = ("battery-sense", "battery-sense-status-log")
COMPONENTS = ("stm32", "e73", "dongle")


def verify_release(root: Path, tag: str, keys: dict) -> None:
    manifest = json.loads((root / "manifest.json").read_text(encoding="utf-8"))
    actual = "_".join(f"{part}-v{manifest[field]}" for part, field in zip(
        COMPONENTS, ("firmwareVersion", "e73FirmwareVersion", "dongleFirmwareVersion")
    ))
    variants = manifest["variants"]
    if (actual != tag or manifest["ncsVersion"] != SDK.name or manifest["production"] is not False
            or set(variants) != set(VARIANTS) or manifest["defaultVariant"] != VARIANTS[0]):
        raise ValueError("Unexpected NCS release matrix or versions")
    verified = {}
    for variant, info in variants.items():
        if info["batterySense"] is not True or info["statusLog"] is not (variant == VARIANTS[1]):
            raise ValueError("Incorrect STM32 variant flags")
        for group, suffix in (("targets", ".hex"), ("updates", ".bin")):
            if set(info[group]) != set(COMPONENTS):
                raise ValueError("Incomplete release manifest")
            for part, entry in info[group].items():
                folder = root / part
                if part == "stm32":
                    folder /= variant
                path = root / entry["file"]
                if (path.parent != folder or path.resolve(strict=True) != path or path.suffix != suffix
                        or not path.is_file() or not 0 < path.stat().st_size == entry["bytes"]):
                    raise ValueError("Invalid firmware file or size")
                if path in verified:
                    if verified[path] != entry:
                        raise ValueError("Inconsistent shared image")
                    continue
                if hashlib.sha256(path.read_bytes()).hexdigest() != entry["sha256"]:
                    raise ValueError("Firmware checksum mismatch")
                if group == "updates":
                    subprocess.run([sys.executable, "-B", IMGTOOL, "verify", "-k", keys[part], path],
                                   check=True)
                verified[path] = entry
    if len(verified) != 8:
        raise ValueError("Expected four factory images and four updates")


def main(tag: str) -> None:
    os.umask(0o077)
    os.environ.update(HAL_STM32_PATH=HAL, GIT_CONFIG_COUNT="1",
                      GIT_CONFIG_KEY_0="safe.directory", GIT_CONFIG_VALUE_0=HAL,
                      CMAKE_BUILD_PARALLEL_LEVEL="8")
    out = Path("/build/artifacts")
    with tempfile.TemporaryDirectory(dir="/tmp") as private:
        keys = {}
        args = [sys.executable, "-B", "/src/build.py", "--target", "release", "--no-archive",
                "--ncs-root", SDK, "--build-root", "/build", "--output-dir", out]
        for part in COMPONENTS:
            key = Path(private) / f"{part}.pem"
            subprocess.run([sys.executable, "-B", IMGTOOL, "keygen", "-t", "ecdsa-p256", "-k", key],
                           check=True)
            keys[part] = key
            args.extend([f"--{part}-key", key])
        subprocess.run(args, check=True)
        verify_release(out, tag, keys)
    print("Verified 8 NCS images and 4 MCUboot signatures with temporary CI keys.")


if __name__ == "__main__":
    main(sys.argv[1])
