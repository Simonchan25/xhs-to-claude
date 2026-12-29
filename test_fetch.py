"""Offline checks for fetch.py's command-line contract."""

import io
import json
import subprocess
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from datetime import datetime
from http.client import IncompleteRead
from pathlib import Path
from unittest.mock import patch
from urllib.error import HTTPError, URLError

import fetch

BILI = "https://www.bilibili.com/video/BVExample"
XHS = "https://www.xiaohongshu.com/explore/abcdef"


class FetchTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()

    def invoke(self, url, status):
        previous = set(self.root.iterdir())
        stdout, stderr = io.StringIO(), io.StringIO()
        with patch.object(fetch, "DOWNLOADS", self.root), patch("sys.argv", ["fetch.py", url]):
            with redirect_stdout(stdout), redirect_stderr(stderr):
                if status:
                    with self.assertRaises(SystemExit) as error:
                        fetch.main()
                    self.assertEqual(error.exception.code, status)
                else:
                    fetch.main()
        (outdir,) = set(self.root.iterdir()) - previous
        if status:
            self.assertEqual(stdout.getvalue(), "")
            self.assertIn(str(outdir), stderr.getvalue())
        else:
            self.assertEqual(stdout.getvalue(), f"{outdir}\n")
            self.assertTrue((outdir / "content.md").is_file())
        return json.loads((outdir / "meta.json").read_text()), stderr.getvalue()

    def test_missing_downloader(self):
        with patch("fetch.shutil.which", return_value=None):
            meta, stderr = self.invoke(BILI, 1)
        self.assertIn("yt-dlp not installed", meta["error"])
        self.assertIn("yt-dlp not installed", stderr)

    def test_failed_probe_with_empty_stderr(self):
        failed = subprocess.CompletedProcess([], 1, "", "")
        with patch("fetch.shutil.which", return_value="yt-dlp"), patch(
            "fetch.run", return_value=failed
        ):
            meta, _ = self.invoke(BILI, 1)
        self.assertTrue(meta["error"])

    def test_download_failure_preserves_metadata(self):
        probe = subprocess.CompletedProcess([], 0, '{"title":"示例"}', "")
        failed = subprocess.CompletedProcess([], 1, "", "download failed")
        with patch("fetch.shutil.which", return_value="yt-dlp"), patch(
            "fetch.run", side_effect=[probe, failed]
        ):
            meta, stderr = self.invoke(BILI, 1)
        self.assertEqual(meta["title"], "示例")
        self.assertIn("download failed", stderr)
        self.assertEqual(meta["videoError"], "download failed")

    def test_missing_output_after_successful_downloader_exit(self):
        ok = subprocess.CompletedProcess([], 0, "{}", "")
        with patch("fetch.shutil.which", return_value="yt-dlp"), patch(
            "fetch.run", return_value=ok
        ):
            meta, _ = self.invoke(BILI, 1)
        self.assertIn("no video file", meta["videoError"])

    def test_empty_download_is_not_a_video(self):
        outdir = self.root
        (outdir / "video.mp4").touch()
        ok = subprocess.CompletedProcess([], 0, "{}", "")
        with patch("fetch.shutil.which", return_value="yt-dlp"), patch(
            "fetch.run", return_value=ok
        ):
            meta = fetch.fetch_bilibili(BILI, outdir)
        self.assertIn("videoError", meta)

    @patch("fetch.datetime")
    @patch("fetch.shutil.which", return_value="yt-dlp")
    def test_retry_cannot_reuse_a_previous_download(self, _which, clock):
        clock.now.return_value = datetime(2026, 12, 28, 10)
        previous = self.root / "20261228_100000_bilibili_BVExample"
        previous.mkdir()
        (previous / "video.mp4").write_bytes(b"old video")
        (previous / "content.md").write_text("old report")
        ok = subprocess.CompletedProcess([], 0, "{}", "")
        with patch("fetch.run", return_value=ok):
            meta, _ = self.invoke(BILI, 1)
        self.assertIn("videoError", meta)
        self.assertEqual((previous / "content.md").read_text(), "old report")
        self.assertFalse((previous / "meta.json").exists())

    def test_unrecognized_page(self):
        with patch("fetch.http", return_value=("<html></html>", XHS)):
            meta, _ = self.invoke(XHS, 1)
        self.assertTrue(meta["error"])

    def test_failed_short_link_has_no_output_directory(self):
        for url in ("https://xhslink.com/example", "https://b23.tv/example"):
            stdout, stderr = io.StringIO(), io.StringIO()
            with self.subTest(url=url), patch.object(fetch, "DOWNLOADS", self.root):
                with patch("sys.argv", ["fetch.py", url]), patch(
                    "fetch.http", side_effect=URLError(TimeoutError())
                ), redirect_stdout(stdout), redirect_stderr(stderr):
                    with self.assertRaises(SystemExit) as error:
                        fetch.main()
                self.assertEqual(error.exception.code, 1)
                self.assertEqual(stdout.getvalue(), "")
                self.assertIn("timed out", stderr.getvalue())
                self.assertEqual(list(self.root.iterdir()), [])

    def test_short_link_reuses_the_resolved_note(self):
        url = "https://xhslink.com/example"
        page = '{"type":"normal","desc":"正文"}'
        with patch("fetch.http", return_value=(page, XHS)) as get:
            meta, _ = self.invoke(url, 0)
        get.assert_called_once_with(url)
        self.assertEqual(meta["url"], XHS)
        self.assertEqual(meta["noteId"], "abcdef")
        self.assertEqual(meta["desc"], "正文")

    def test_failed_page_request_writes_diagnostics(self):
        url = XHS + "?signature=private"
        with patch("fetch.http", side_effect=HTTPError(url, 403, "Forbidden", {}, None)):
            meta, stderr = self.invoke(url, 1)
        self.assertIn("HTTP 403", meta["error"])
        self.assertIn(meta["error"], stderr)
        self.assertNotIn("signature", stderr)
        self.assertFalse((next(self.root.iterdir()) / "content.md").exists())

    def test_interrupted_video_keeps_the_note(self):
        page = '{"type":"video","title":"示例","masterUrl":"https://example.org/video"}'
        with patch("fetch.http", side_effect=[(page, XHS), IncompleteRead(b"part", 10)]):
            with patch("fetch.process_video") as process:
                meta, stderr = self.invoke(XHS, 1)
        process.assert_not_called()
        self.assertEqual(meta["title"], "示例")
        self.assertIn("incomplete", meta["videoError"])
        self.assertIn(meta["videoError"], stderr)
        self.assertEqual([p.name for p in next(self.root.iterdir()).iterdir()], ["meta.json"])

    def test_video_without_media_url(self):
        with patch("fetch.http", return_value=('{"type":"video","title":"示例"}', XHS)):
            meta, _ = self.invoke(XHS, 1)
        self.assertTrue(meta["videoError"])

    def test_empty_video_response(self):
        page = '{"type":"video","masterUrl":"https://example.org/video.mp4"}'
        with patch("fetch.http", side_effect=[(page, XHS), (b"", "")]):
            meta, _ = self.invoke(XHS, 1)
        self.assertIn("videoError", meta)
        self.assertNotIn("videoFile", meta)

    def test_error_page_in_place_of_video_is_not_a_success(self):
        page = '{"type":"video","masterUrl":"https://example.org/video.mp4"}'
        failed = subprocess.CompletedProcess([], 1, "", "Invalid data")
        with patch("fetch.http", side_effect=[(page, XHS), (b"<html>Error</html>", "")]):
            with patch("fetch.run", return_value=failed), patch(
                "fetch.transcribe", return_value=None
            ) as transcribe:
                meta, stderr = self.invoke(XHS, 1)
        self.assertIn("ffmpeg", stderr)
        self.assertIn("videoError", meta)
        self.assertEqual(meta["frames"], [])
        self.assertFalse((next(self.root.iterdir()) / "content.md").exists())
        transcribe.assert_not_called()

    def test_no_usable_frames_after_bilibili_download(self):
        def run(cmd):
            if "-o" in cmd:
                Path(cmd[cmd.index("-o") + 1].replace("%(ext)s", "mp4")).write_bytes(b"bad")
            if cmd[0] == "ffmpeg":
                Path(next(arg for arg in cmd if arg.endswith(".jpg"))).touch()
            return subprocess.CompletedProcess(cmd, 0, '{"duration":12}', "")

        with patch("fetch.shutil.which", return_value="yt-dlp"), patch("fetch.run", side_effect=run):
            with patch("fetch.transcribe", return_value=None) as transcribe:
                meta, _ = self.invoke(BILI, 1)
        self.assertIn("videoError", meta)
        self.assertEqual(meta["frames"], [])
        transcribe.assert_not_called()

    def test_missing_ffprobe_preserves_video_metadata(self):
        page = '{"type":"video","masterUrl":"https://example.org/video.mp4"}'
        with patch("fetch.http", side_effect=[(page, XHS), (b"video", "")]):
            with patch("fetch.run", side_effect=FileNotFoundError(2, "not found", "ffprobe")):
                meta, stderr = self.invoke(XHS, 1)
        self.assertIn("ffprobe", stderr)
        self.assertEqual(meta["videoFile"], "video.mp4")
        self.assertIn("videoError", meta)

    def test_short_video_with_unknown_duration_keeps_its_frame(self):
        def run(cmd):
            if cmd[0] == "ffmpeg":
                frame_pattern = next(arg for arg in cmd if arg.endswith(".jpg"))
                Path(frame_pattern % 1).write_bytes(b"frame")
            return subprocess.CompletedProcess(cmd, 0, "N/A", "")

        page = '{"type":"video","masterUrl":"https://example.org/video.mp4"}'
        with patch("fetch.http", side_effect=[(page, XHS), (b"video", "")]):
            with patch("fetch.run", side_effect=run), patch("fetch.TRANSCRIBE", False):
                meta, _ = self.invoke(XHS, 0)
        self.assertEqual(meta["frames"], ["frame_001.jpg"])

    def test_photo_note(self):
        page = '{"type":"normal","urlDefault":"https://example.org/1040g1"}'
        with patch("fetch.http", side_effect=[(page, XHS), (b"image", "")]):
            meta, _ = self.invoke(XHS, 0)
        self.assertEqual(meta["images"], ["images/00.jpg"])

    def test_empty_note(self):
        page = '{"type":"normal","urlDefault":"https://example.org/1040g1"}'
        with patch("fetch.http", side_effect=[(page, XHS), (b"", "")]):
            meta, _ = self.invoke(XHS, 1)
        self.assertTrue(meta["error"])
        self.assertEqual(meta["images"], [])

    def test_text_survives_missing_images(self):
        with patch("fetch.http", return_value=('{"type":"normal","desc":"正文"}', XHS)):
            meta, _ = self.invoke(XHS, 0)
        self.assertEqual(meta["desc"], "正文")

    def test_escaped_quotes_in_note_text(self):
        title = '测试 "A" 和 B'
        desc = '正文包含 "quoted words"。\n路径 C:\\notes\\ 和表情 🎬'
        author = '作者 "小李"'
        page = json.dumps(
            {"type": "normal", "title": title, "desc": desc, "nickname": author},
            ensure_ascii=False, separators=(",", ":"),
        )
        with patch("fetch.http", return_value=(page, XHS)):
            meta, _ = self.invoke(XHS, 0)
        report = (next(self.root.iterdir()) / "content.md").read_text()
        for key, value in (("title", title), ("desc", desc), ("author", author)):
            self.assertEqual(meta[key], value)
            self.assertIn(value, report)

    @patch("fetch.TRANSCRIBE", True)
    @patch("fetch.shutil.which", return_value="mlx_whisper")
    def test_missing_transcript_keeps_downloaded_video(self, _which):
        page = '{"type":"video","masterUrl":"https://example.org/video.mp4"}'
        ok = subprocess.CompletedProcess([], 0, "", "")
        with patch("fetch.http", side_effect=[(page, XHS), (b"video", "")]):
            with patch("fetch.run", return_value=ok), patch(
                "fetch.extract_frames", return_value=["frame_00.jpg"]
            ):
                meta, stderr = self.invoke(XHS, 0)
        self.assertEqual(meta["videoFile"], "video.mp4")
        self.assertIn(meta["transcript"]["error"], stderr)


if __name__ == "__main__":
    unittest.main()
