"""Development signing entry point. Runs only inside the offline SIF."""

import base64
import hashlib
import json
import os
import subprocess
import sys
from pathlib import Path

SDK = Path("/opt/ncs/v3.4.1")
HAL = "/extra/hal_stm32"
IMGTOOL = SDK / "bootloader/mcuboot/scripts/imgtool.py"
VARIANTS = ("battery-sense", "battery-sense-status-log")
# SHA-256 over DER SubjectPublicKeyInfo. Never derive the expected values from the mount.
FINGERPRINTS = {
    "stm32": "1fe78229bf540cb94709244d695940af4de9ccaf9bb9f6d0aeeabad9d6223683",
    "e73": "cb459393bb0282d69cf14ddc9e95c94bed1002bbce7d9a18da073be7476b3eb1",
    "dongle": "35ecab898fd52ef64247eeaffccc03cea3cd98706bdf6b0cf3376a87243ac2eb",
}
COMPONENTS = tuple(FINGERPRINTS)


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
    from cryptography.hazmat.primitives import serialization as pem

    keys = {part: Path("/keys") / f"{part}-signing.pem" for part in COMPONENTS}
    public = {}
    args = [sys.executable, "-B", "/src/build.py", "--target", "release",
            "--ncs-root", SDK, "--build-root", "/build", "--output-dir", out]
    for part, key in keys.items():
        signing = pem.load_pem_private_key(key.read_bytes(), password=None)
        der = signing.public_key().public_bytes(pem.Encoding.DER, pem.PublicFormat.SubjectPublicKeyInfo)
        if hashlib.sha256(der).hexdigest() != FINGERPRINTS[part]:
            raise ValueError(f"Wrong development key for {part}")
        public[part] = base64.b64encode(der).decode("ascii")
        args.extend([f"--{part}-key", key])
    subprocess.run(args, check=True)
    verify_release(out, tag, keys)
    Path("/build/public.json").write_text(json.dumps(public), encoding="ascii")
    print("Verified 8 NCS images and 4 MCUboot development signatures.")


if __name__ == "__main__":
    main(sys.argv[1])
