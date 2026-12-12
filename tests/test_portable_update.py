"""Check release channels and reversible portable installation without network access."""
import hashlib
import io
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch
from urllib.error import URLError
from zipfile import ZipFile

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tools"))
import portable_update as update


class PortableUpdateTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()

    def test_channels(self):
        rows = [{"tag_name": tag, "prerelease": tag != "v1.0.0"} for tag in
                ("v1.0.1-beta.2", "v1.0.0", "v1.0.1-beta.10", "v1.0.1", "nightly")]
        rows[3]["draft"] = True
        self.assertIs(update.choose_release(rows, True), rows[2])
        self.assertIs(update.choose_release(rows, False), rows[1])
        self.assertIsNone(update.choose_release(rows[2:], False))
        self.assertIsNone(update.select(rows[2], "1.0.1"))

    def test_asset(self):
        name = "MuvLuvGGX-v1.0.0-windows-x64.zip"
        url = f"https://github.com/{update.REPO}/releases/download/v1.0.0/{name}"
        asset = dict(name=name, browser_download_url=url, size=3, digest="sha256:" + "0"*64)
        row = dict(tag_name="v1.0.0", assets=[asset])
        version, *args = update.select(row, "0.9.9")
        self.assertEqual(version, "1.0.0")
        src = self.root / "source"
        src.write_bytes(b"123")
        with src.open("rb") as stream, patch.object(update, "request", return_value=stream):
            stream.geturl = lambda: url
            with self.assertRaisesRegex(ValueError, "SHA-256 mismatch"):
                update.download(*args, self.root / "copy")
        for key in ("name", "browser_download_url", "digest"):
            with patch.dict(asset, {key: "wrong"}), self.assertRaises(ValueError):
                update.select(row, "0.9.9")

    def test_unpack(self):
        archive = self.root / "release.zip"
        with ZipFile(archive, "w") as z:
            for name in update.REQUIRED:
                z.writestr(name, '{\n"version": "1.0.0"\n}')
            z.writestr("config/config.json", "reset")
            z.writestr("resource/data/private.json", "reset")
        update.unpack(archive, self.root / "ok", "1.0.0")
        self.assertFalse((self.root / "ok/config/config.json").exists())
        self.assertFalse((self.root / "ok/resource/data/private.json").exists())
        with self.assertRaises(ValueError):
            update.unpack(archive, self.root / "bad", "1.0.1")
        with ZipFile(archive, "a") as z:
            z.writestr("src/../../outside", "bad")
        with self.assertRaises(ValueError):
            update.unpack(archive, self.root / "evil", "1.0.0")
        self.assertFalse((self.root / "outside").exists())

    def test_rollback(self):
        stage = self.root / "stage"
        stage.mkdir()
        (stage / "Muv-Luv.exe").write_bytes(b"new")
        (stage / "main.py").write_bytes(b"new")
        (self.root / "Muv-Luv.exe").write_bytes(b"old")
        (self.root / "main.py").mkdir()
        with self.assertRaises(ValueError):
            update.install(self.root, stage, self.root / "backup")
        self.assertEqual((self.root / "Muv-Luv.exe").read_bytes(), b"old")

    def test_download_range_resume_and_retry(self):
        payload = b"hello-" * 1000
        digest = hashlib.sha256(payload).hexdigest()
        url = f"https://github.com/{update.REPO}/releases/download/v1.0.0/pkg.zip"

        class FakeResponse(io.BytesIO):
            def __init__(self, data, status=200, headers=None, raise_after=None):
                super().__init__(data)
                self.status = status
                self.headers = headers or {}
                self._raise_after = raise_after
                self._sent = 0

            def geturl(self):
                return url

            def read(self, n=-1):
                if self._raise_after is not None:
                    if self._sent >= self._raise_after:
                        raise URLError("reset")
                    rem = self._raise_after - self._sent
                    n = rem if n < 0 else min(n, rem)
                chunk = super().read(n)
                self._sent += len(chunk)
                return chunk

        seen_headers = []
        responses = [
            FakeResponse(payload[:1500], status=200),
            URLError("transient"),
            FakeResponse(payload[1500:3500], status=206, headers={"Content-Range": f"bytes 1500-3499/{len(payload)}"}, raise_after=1000),
            FakeResponse(payload[2500:], status=206, headers={"Content-Range": f"bytes 2500-{len(payload)-1}/{len(payload)}"}),
        ]

        def fake_request(req_url, headers=None):
            seen_headers.append(headers)
            item = responses.pop(0)
            if isinstance(item, Exception):
                raise item
            return item

        dest = self.root / "resumed.zip"
        with patch.object(update, "request", side_effect=fake_request), patch.object(update.time, "sleep"):
            update.download(url, len(payload), digest, dest)
        self.assertEqual(dest.read_bytes(), payload)
        self.assertEqual(seen_headers, [None, {"Range": "bytes=1500-"}, {"Range": "bytes=1500-"}, {"Range": "bytes=2500-"}])

        # Server ignores Range and replies 200 with full body -> file resets cleanly.
        seen_headers.clear()
        responses_200 = [
            FakeResponse(payload[:1200], status=200),
            FakeResponse(payload, status=200),
        ]

        def fake_request_200(req_url, headers=None):
            seen_headers.append(headers)
            return responses_200.pop(0)

        dest2 = self.root / "reset200.zip"
        with patch.object(update, "request", side_effect=fake_request_200), patch.object(update.time, "sleep"):
            update.download(url, len(payload), digest, dest2)
        self.assertEqual(dest2.read_bytes(), payload)
        self.assertEqual(seen_headers, [None, {"Range": "bytes=1200-"}])
