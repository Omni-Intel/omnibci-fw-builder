"""Fetch one immutable GitHub Actions snapshot without persisting credentials."""

import http.client
import io
import json
import re
import tarfile
import time
from pathlib import Path
from urllib.parse import urlsplit

from .projects import Project

MAX_ARCHIVE = 32 << 20


def request(host, path, token=None, *, missing_ok=False):
    headers = {"User-Agent": "omnibci-fw-builder", "Accept": "application/vnd.github+json"}
    if token:
        if host != "api.github.com":
            raise ValueError("Unexpected API host")
        headers["Authorization"] = f"Bearer {token}"
    for attempt in range(5):
        conn = http.client.HTTPSConnection(host, timeout=10)
        try:
            conn.request("GET", path, headers=headers)
            response = conn.getresponse()
            if response.status == 200:
                data = response.read(MAX_ARCHIVE + 1)
                if len(data) > MAX_ARCHIVE:
                    raise ValueError("GitHub response too large")
                return data
            if response.status == 302 and host == "api.github.com":
                url = urlsplit(response.getheader("Location", ""))
                if url.scheme != "https" or url.netloc != "codeload.github.com":
                    raise ValueError("Unexpected GitHub download host")
                # The signed URL is temporary. Never forward API credentials or log it.
                return request(url.netloc, url.path + ("?" + url.query if url.query else ""))
            if response.status == 404 and missing_ok:
                return None
            if response.status < 500:
                raise RuntimeError(f"GitHub request failed (HTTP {response.status})")
        except (OSError, http.client.HTTPException):
            pass
        finally:
            conn.close()
        if attempt < 4:
            time.sleep(attempt + 1)
    raise RuntimeError(f"Unable to fetch firmware data from {host}")


def snapshot(project: Project, commit: str, dest: Path, token: str) -> None:
    if not re.fullmatch("[a-f0-9]{40}", commit):
        raise ValueError("Expected a full commit ID")
    data = request("api.github.com", f"/repos/{project.repository}/tarball/{commit}", token)
    with tarfile.open(fileobj=io.BytesIO(data), mode="r:gz") as archive:
        if archive.pax_headers.get("comment") != commit:
            raise ValueError("GitHub archive commit mismatch")
        top = archive.next()
        if not top or not top.isdir() or "/" in top.name or top.name in (".", ".."):
            raise ValueError("Invalid repository root")
        total = 0
        dest.mkdir()
        for item in archive:
            if item is top:
                continue
            name = item.name.removeprefix(top.name + "/")
            total += item.size
            if (item.name == name or not name or not (item.isfile() or item.isdir())
                    or set(name.split("/")) & {"", ".", "..", ".git"} or total > MAX_ARCHIVE):
                raise ValueError("Unsupported repository archive entry")
            archive.extract(item.replace(name=name), dest, filter="data")


def tag_matches(project: Project, tag: str, commit: str, token: str) -> bool:
    base = f"/repos/{project.repository}/git"
    data = request("api.github.com", f"{base}/ref/tags/{tag}", token, missing_ok=True)
    if data is None:
        return False
    ref = json.loads(data)
    if ref["ref"] != f"refs/tags/{tag}":
        raise ValueError("Unexpected tag reference")
    obj = ref["object"]
    for _ in range(8):
        if obj["type"] != "tag":
            return obj["type"] == "commit" and obj["sha"] == commit
        if not re.fullmatch("[0-9a-f]{40}", obj["sha"]):
            raise ValueError("Invalid annotated tag ID")
        obj = json.loads(request("api.github.com", f"{base}/tags/{obj['sha']}", token))["object"]
    raise ValueError("Too many nested annotated tags")
