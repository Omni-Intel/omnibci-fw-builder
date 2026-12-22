import io
import json
import os
import tarfile
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

from firmware.ci import gate
from firmware.github import request, snapshot
from firmware.projects import PROJECTS


class GitHubTests(unittest.TestCase):
    project = PROJECTS["esp32"]
    sha = "c" * 40

    def archive(self, name="root/VERSION", sha=None):
        buf = io.BytesIO()
        with tarfile.open(fileobj=buf, mode="w:gz", pax_headers={"comment": sha or self.sha}) as tar:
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
                with patch("firmware.github.request", return_value=bad), self.assertRaises(ValueError):
                    snapshot(self.project, self.sha, dest, "fixture")

    def test_api_gate(self):
        tag = {"type": "tag", "sha": "e" * 40}
        commit = {"type": "commit", "sha": self.sha}
        elsewhere = {"type": "commit", "sha": "f" * 40}

        def ref(obj):
            return json.dumps({"ref": "refs/tags/v1.2.3", "object": obj})

        for messages, expected in [
            ([None], True),
            ([ref(commit)], False),
            ([ref(elsewhere)], True),
            ([ref(tag), ref(commit)], False),
            ([ref(tag), ref(elsewhere)], True),
        ]:
            with patch.dict(os.environ, OMNI_GITHUB_TOKEN="fixture"), patch(
                "firmware.github.request", side_effect=[self.archive(), *messages]
            ) as get:
                self.assertEqual(gate(self.project, None, "push", "branch", self.sha), expected)
                self.assertTrue(get.call_args_list[1].args[1].endswith("/git/ref/tags/v1.2.3"))

    def test_download_redirect_does_not_forward_token(self):
        with patch("http.client.HTTPSConnection") as http:
            first, second = http.return_value, MagicMock()
            http.side_effect = [first, second]
            redirect = first.getresponse.return_value
            redirect.status = 302
            redirect.getheader.return_value = "https://codeload.github.com/org/repo/tar.gz/sha?x=1"
            second.getresponse.return_value.status = 200
            second.getresponse.return_value.read.return_value = b"file"
            self.assertEqual(request("api.github.com", "/test", "fixture"), b"file")
            self.assertNotIn("Authorization", second.request.call_args.kwargs["headers"])

    def test_reject_external_redirect(self):
        with patch("http.client.HTTPSConnection") as http:
            reply = http.return_value.getresponse.return_value
            reply.status = 302
            reply.getheader.return_value = "https://example.invalid/snapshot"
            with self.assertRaises(ValueError):
                request("api.github.com", "/test", "fixture")
            http.assert_called_once()
