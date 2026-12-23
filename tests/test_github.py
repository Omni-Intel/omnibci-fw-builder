import io
import tarfile
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

from fw_builder.config import PROJECTS
from fw_builder.snapshot import request, snapshot


class GitHubTests(unittest.TestCase):
    project = PROJECTS["esp32"]
    sha = "c" * 40

    def archive(self, name="root/VERSION", sha=None):
        buf = io.BytesIO()
        with tarfile.open(
            fileobj=buf, mode="w:gz", pax_headers={"comment": sha or self.sha}
        ) as tar:
            top = tarfile.TarInfo("root")
            top.type = tarfile.DIRTYPE
            tar.addfile(top)
            entry = tarfile.TarInfo(name)
            entry.size = 5
            tar.addfile(entry, io.BytesIO(b"1.2.3"))
        return buf.getvalue()

    def test_commit_and_path(self):
        with tempfile.TemporaryDirectory() as tmp:
            dest = Path(tmp) / "src"
            for bad in (self.archive(sha="d" * 40), self.archive("root/../VERSION")):
                with (
                    patch("fw_builder.snapshot.request", return_value=bad),
                    self.assertRaises(ValueError),
                ):
                    snapshot(self.project, self.sha, dest, "fixture")

    def test_download_redirect_does_not_forward_token(self):
        with patch("http.client.HTTPSConnection") as http:
            first, second = http.return_value, MagicMock()
            http.side_effect = [first, second]
            redirect = first.getresponse.return_value
            redirect.status = 302
            redirect.getheader.return_value = (
                "https://codeload.github.com/org/repo/tar.gz/sha?x=1"
            )
            second.getresponse.return_value.status = 200
            second.getresponse.return_value.read.return_value = b"file"
            self.assertEqual(request("api.github.com", "/test", "fixture"), b"file")
            self.assertNotIn(
                "Authorization", second.request.call_args.kwargs["headers"]
            )

    def test_reject_external_redirect(self):
        with patch("http.client.HTTPSConnection") as http:
            reply = http.return_value.getresponse.return_value
            reply.status = 302
            reply.getheader.return_value = "https://example.invalid/snapshot"
            with self.assertRaises(ValueError):
                request("api.github.com", "/test", "fixture")
            http.assert_called_once()
