"""Validate ESP32-C3 images independently of their filenames before publication."""

import hashlib
import json
import struct
from pathlib import Path

from .projects import PROJECTS, Project

APP_OFFSET = 0x20000
SLOT_BYTES = 0x1E0000
PARTITIONS = [
    (1, 2, 0x9000, 0x6000, b"nvs"),
    (1, 1, 0xF000, 0x1000, b"phy_init"),
    (1, 0, 0x10000, 0x2000, b"otadata"),
    (0, 0x10, APP_OFFSET, SLOT_BYTES, b"ota_0"),
    (0, 0x11, 0x200000, SLOT_BYTES, b"ota_1"),
]


def checksum(path: Path) -> str:
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def read_file(root: Path, relative: str, limit: int = 32 << 20) -> bytes:
    # No links, device nodes or paths outside the isolated output tree.
    if Path(relative).is_absolute() or ".." in Path(relative).parts:
        raise ValueError("Invalid artifact path")
    path = root / relative
    if path.resolve(strict=True) != path or not path.is_file() or not 0 < path.stat().st_size <= limit:
        raise ValueError(f"Invalid artifact: {relative}")
    return path.read_bytes()


def validate_images(board: str, version: str, factory: bytes, app: bytes) -> None:
    if not 320 <= len(app) <= SLOT_BYTES or app[0] != 0xE9 or app[12:14] != b"\x05\x00":
        raise ValueError("Invalid ESP32-C3 application or slot size")
    if app[23] != 1 or hashlib.sha256(app[:-32]).digest() != app[-32:]:
        raise ValueError("Application SHA-256 mismatch")
    if (
        app[32:36] != struct.pack("<I", 0xABCD5432)
        or app[48:80].split(b"\0", 1)[0] != version.encode()
        or app[80:112].split(b"\0", 1)[0] != f"omnibci_esp32c3_{board}".encode()
    ):
        raise ValueError("Wrong application descriptor, board or version")
    if factory[:1] != b"\xe9" or factory[APP_OFFSET:] != app:
        raise ValueError("Factory image does not contain the expected application")
    if factory[0x10000:0x12000] != b"\xff" * 0x2000:
        raise ValueError("Factory OTA metadata must be erased")
    table = factory[0x8000:0x9000]
    for index, expected in enumerate(PARTITIONS):
        magic, kind, sub, start, length, name, flags = struct.unpack_from("<HBBII16sI", table, index * 32)
        actual = (kind, sub, start, length, name.rstrip(b"\0"))
        if magic != 0x50AA or actual != expected or flags:
            raise ValueError("Unexpected ESP32 partition layout")
    pos = len(PARTITIONS) * 32
    digest = hashlib.md5(table[:pos], usedforsecurity=False).digest()  # ESP-IDF table format
    if table[pos : pos + 2] != b"\xeb\xeb" or table[pos + 16 : pos + 32] != digest:
        raise ValueError("Invalid ESP32 partition table checksum")


def checksums(dist: Path) -> str:
    return "".join(f"{checksum(p)}  {p.name}\n" for p in sorted(dist.iterdir()) if p.name != "SHA256SUMS")


def package(project: Project, board: str, version: str, build: Path, dist: Path, metadata: dict) -> None:
    name = f"omnibci_esp32c3_{board}"
    description = json.loads(read_file(build, "project_description.json"))
    config = json.loads(read_file(build, "config/sdkconfig.json"))
    if (
        description["project_name"] != name
        or description["project_version"] != version
        or description["target"] != "esp32c3"
        or description["git_revision"] != project.idf
        or config["ESPTOOLPY_FLASHSIZE"] != "4MB"
        or not config["BOOTLOADER_APP_ROLLBACK_ENABLE"]
    ):
        raise ValueError("Unexpected project, version, SDK, flash or rollback configuration")

    factory = read_file(build, "factory.bin")
    app = read_file(build, f"{name}.bin")
    validate_images(board, version, factory, app)
    prefix = f"omnibci-8ch-{board}-v{version.removeprefix('V')}"
    payloads = {
        "factory": (f"{prefix}-factory.bin", factory),
        "ota": (f"{prefix}-ota.bin", app),
        "symbols": (f"{prefix}.elf", read_file(build, f"{name}.elf")),
    }
    if board != "v2":
        # Retain the project's original release manifest and its filename.
        native = f"{prefix}-manifest.json"
        raw = read_file(build, f"artifacts/{native}")
        vendor = json.loads(raw)
        if vendor["board"] != board or vendor["version"] != version:
            raise ValueError("Board manifest mismatch")
        for kind in ("factory", "ota"):
            filename, data = payloads[kind]
            entry = vendor["artifacts"][kind]
            if entry != {"file": filename, "bytes": len(data), "sha256": hashlib.sha256(data).hexdigest()}:
                raise ValueError(f"Invalid {kind} manifest")
        payloads["board_manifest"] = (native, raw)

    dist.mkdir()
    manifest = {
        **metadata,
        "repository": project.repository,
        "project": project.name,
        "board": board,
        "device": project.boards[board],
        "version": version,
        "chip": "esp32c3",
        "esp_idf": project.idf,
        "image": project.image,
        "signed": False,
        "artifacts": {},
    }
    for kind, (filename, data) in payloads.items():
        (dist / filename).write_bytes(data)
        manifest["artifacts"][kind] = {
            "file": filename,
            "bytes": len(data),
            "sha256": hashlib.sha256(data).hexdigest(),
        }
    (dist / "manifest.json").write_bytes((json.dumps(manifest, indent=2) + "\n").encode())
    (dist / "SHA256SUMS").write_bytes(checksums(dist).encode("ascii"))
    verify(dist)


def verify(dist: Path) -> dict:
    dist = dist.resolve()
    if any(p.is_symlink() or not p.is_file() for p in dist.iterdir()):
        raise ValueError("Bundle must contain regular files only")
    if read_file(dist, "SHA256SUMS").decode("ascii") != checksums(dist):
        raise ValueError("Bundle SHA-256 mismatch")
    manifest = json.loads(read_file(dist, "manifest.json"))
    project = PROJECTS[manifest["project"]]
    board = manifest["board"]
    if project.boards[board] != manifest["device"] or project.repository != manifest["repository"]:
        raise ValueError("Device or repository mismatch")
    if project.ncs:
        from .ncs_bundle import verify_ncs
        verify_ncs(dist, manifest)
        return manifest
    files = {}
    for kind, entry in manifest["artifacts"].items():
        data = read_file(dist, entry["file"])
        if len(data) != entry["bytes"] or hashlib.sha256(data).hexdigest() != entry["sha256"]:
            raise ValueError(f"Manifest digest mismatch for {kind}")
        files[kind] = data
    validate_images(board, manifest["version"], files["factory"], files["ota"])
    if not files["symbols"].startswith(b"\x7fELF"):
        raise ValueError("Missing ELF symbol file")
    return manifest
