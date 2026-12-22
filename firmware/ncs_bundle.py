"""Validate NCS development bundles without mounting private keys on the archive receiver."""

import base64
import hashlib
import io
import json
import lzma
import re
import struct
import subprocess
import tarfile
import tempfile
from pathlib import Path, PurePosixPath

from .artifacts import checksums, read_file, verify
from .ncs import COMPONENTS, FINGERPRINTS, SDK, VARIANTS

NCS_LOG = b"Verified 8 development images and 4 MCUboot signatures.\n"
RADIO = {"e73": "e73_dual-2m-esb", "dongle": "dongle_esb-2m"}
VERSION = r"([0-9]{1,3}\.[0-9]{1,3}\.[0-9]{1,5})"


def digest(data):
    return hashlib.sha256(data).hexdigest()


def verify_update(data, part, version, public):
    # MCUboot image header and unprotected TLVs in our ECDSA-P256 profile.
    # https://docs.mcuboot.com/design.html#image-format
    if len(data) < 32 or data[:4] != bytes.fromhex("3db8f396"):
        raise ValueError("Invalid MCUboot header")
    header, protected, size = struct.unpack_from("<HHI", data, 8)
    end = header + size
    if (header != (1024 if part == "stm32" else 512) or protected or not size or end + 80 >= len(data)
            or ".".join(map(str, struct.unpack_from("<BBH", data, 20))) != version):
        raise ValueError("Unexpected MCUboot layout or version")
    tlv = data[end:]
    if (struct.unpack_from("<4H", tlv) != (0x6907, len(tlv), 0x10, 32)
            or tlv[8:40] != hashlib.sha256(data[:end]).digest()
            or struct.unpack_from("<HH", tlv, 40) != (1, 32)
            or tlv[44:76].hex() != FINGERPRINTS[part] or digest(public) != FINGERPRINTS[part]
            or struct.unpack_from("<HH", tlv, 76) != (0x22, len(tlv) - 80)):
        raise ValueError("Wrong MCUboot digest, development key or signature type")
    with tempfile.TemporaryDirectory() as tmp:
        key = Path(tmp) / "pub.der"
        sig = Path(tmp) / "signature"
        key.write_bytes(public)
        sig.write_bytes(tlv[80:])
        result = subprocess.run(["openssl", "dgst", "-sha256", "-keyform", "DER", "-verify", key,
                                 "-signature", sig], input=data[:end], capture_output=True)
        if result.returncode:
            raise ValueError("Invalid MCUboot development signature")


def unpack(data, stem, allowed):
    # Bound the dictionary and total expanded size before parsing tar metadata.
    decoder = lzma.LZMADecompressor(format=lzma.FORMAT_XZ, memlimit=64 << 20)
    try:
        raw = decoder.decompress(data, max_length=16 << 20)
        if not decoder.eof or decoder.unused_data or b"PRIVATE KEY-----" in raw:
            raise ValueError("Unsafe NCS archive")
        dirs = {str(p) for name in allowed for p in (PurePosixPath(stem) / name).parents}
        files = {}
        with tarfile.open(fileobj=io.BytesIO(raw), mode="r:") as archive:
            for member in archive:
                if member.isdir() and member.name in dirs:
                    dirs.remove(member.name)
                    continue
                name = member.name.removeprefix(stem + "/")
                if (not member.name.startswith(stem + "/") or name not in allowed or name in files
                        or not member.isreg() or member.issparse() or member.size <= 0):
                    raise ValueError("Unexpected NCS archive member")
                files[name] = archive.extractfile(member).read()
            if files.keys() != allowed or any(raw[archive.offset:]):
                raise ValueError("Incomplete NCS archive or trailing data")
        return files
    except (tarfile.TarError, lzma.LZMAError) as exc:
        raise ValueError("Invalid NCS archive") from exc


def verify_ncs(dist, info):
    tag = info["version"]
    versions = re.fullmatch("_".join(f"{part}-v{VERSION}" for part in COMPONENTS), tag)
    stem = "omnibci-fw-stm32_" + tag
    name = stem + ".tar.xz"
    if (not versions or info["board"] != "release" or info["signed"] is not True or info["profile"] != "development"
            or info["fingerprints"] != FINGERPRINTS or set(info["public_keys"]) != set(COMPONENTS)
            or {p.name for p in dist.iterdir()} != {name, "manifest.json", "SHA256SUMS"}):
        raise ValueError("Unexpected development bundle")
    data = read_file(dist, name)
    if info["artifacts"] != {"release": {"file": name, "bytes": len(data), "sha256": digest(data)}}:
        raise ValueError("NCS package digest mismatch")
    images = {f"stm32/{variant}/stm32_update.bin": f"stm32/{variant}/stm32_factory.hex"
              for variant in VARIANTS}
    images.update({f"{part}/{base}-update.bin": f"{part}/{base}.hex" for part, base in RADIO.items()})
    allowed = set(images) | set(images.values()) | {"manifest.json"}
    allowed.update(f"stm32/{v}/build-metadata.json" for v in VARIANTS)
    files = unpack(data, stem, allowed)
    native = json.loads(files["manifest.json"])
    fields = ("firmwareVersion", "e73FirmwareVersion", "dongleFirmwareVersion")
    if (tuple(native[k] for k in fields) != versions.groups() or native["ncsVersion"] != SDK.name
            or native["production"] is not False or native["defaultVariant"] != VARIANTS[0]
            or set(native["variants"]) != set(VARIANTS)):
        raise ValueError("Invalid NCS release matrix")
    for update, factory in images.items():
        part = update.split("/")[0]
        public = base64.b64decode(info["public_keys"][part], validate=True)
        verify_update(files[update], part, versions.group(COMPONENTS.index(part) + 1), public)
        for variant in VARIANTS:
            if part == "stm32" and update.split("/")[1] != variant:
                continue
            record = native["variants"][variant]
            if record["batterySense"] is not True or record["statusLog"] is not (variant == VARIANTS[1]):
                raise ValueError("Invalid variant flags")
            for group, path in (("updates", update), ("targets", factory)):
                if record[group][part] != {"file": path, "bytes": len(files[path]), "sha256": digest(files[path])}:
                    raise ValueError("NCS image does not match its manifest")


def package_ncs(project, board, version, build, dist, metadata):
    name = f"omnibci-fw-stm32_{version}.tar.xz"
    # Package only the native archive and the public provenance produced by this job.
    data = read_file(build, name)
    manifest = dict(metadata, repository=project.repository, project=project.name, board=board,
                    device=project.boards[board], version=version, image=project.image, signed=True,
                    profile="development", fingerprints=FINGERPRINTS,
                    public_keys=json.loads(read_file(build, "public.json", 2048)),
                    artifacts={"release": dict(file=name, bytes=len(data), sha256=digest(data))})
    dist.mkdir()
    (dist / name).write_bytes(data)
    (dist / "manifest.json").write_text(json.dumps(manifest, indent=2) + "\n", encoding="ascii")
    (dist / "SHA256SUMS").write_bytes(checksums(dist).encode("ascii"))
    verify(dist)
