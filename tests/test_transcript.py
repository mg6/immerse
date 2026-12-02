import subprocess
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from immerse.transcript import (
    RateLimitError,
    TranscriptManager,
    cookies_browser_from_player,
    download_youtube_subtitles,
    extract_youtube_id,
    parse_subtitles,
)


class TranscriptTests(unittest.TestCase):
    def test_extract_youtube_id(self) -> None:
        self.assertEqual(
            extract_youtube_id("https://www.youtube.com/watch?v=dQw4w9WgXcQ&t=10"),
            "dQw4w9WgXcQ",
        )
        self.assertEqual(
            extract_youtube_id("https://youtu.be/dQw4w9WgXcQ"),
            "dQw4w9WgXcQ",
        )
        self.assertEqual(
            extract_youtube_id("https://www.youtube.com/shorts/abcDEF12345"),
            "abcDEF12345",
        )
        self.assertIsNone(extract_youtube_id("https://example.com/video.mp4"))
        self.assertIsNone(extract_youtube_id(None))

    def test_parse_vtt_with_tags_and_rolling_duplicates(self) -> None:
        vtt = """WEBVTT
Kind: captions
Language: en

00:00:01.000 --> 00:00:03.000 align:start position:0%
Hello <00:00:01.500><c>world</c>

00:00:03.000 --> 00:00:05.500
Hello world
How are &amp; you?
"""
        cues = parse_subtitles(vtt)
        self.assertEqual(len(cues), 2)
        self.assertEqual(cues[0].text, "Hello world")
        self.assertAlmostEqual(cues[0].start, 1.0)
        self.assertEqual(cues[1].text, "How are & you?")
        self.assertAlmostEqual(cues[1].end, 5.5)

    def test_parse_srt(self) -> None:
        srt = """1
00:00:00,500 --> 00:00:02,250
First line.

2
00:00:02,500 --> 00:00:04,000
Second line.
"""
        cues = parse_subtitles(srt)
        self.assertEqual(len(cues), 2)
        self.assertEqual(cues[0].text, "First line.")
        self.assertAlmostEqual(cues[0].start, 0.5)
        self.assertAlmostEqual(cues[0].end, 2.25)

    def test_manager_uses_disk_cache_and_downloader(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cache_dir = Path(tmp)
            calls: list[str] = []

            def fake_downloader(url: str, video_id: str, video_dir: Path, sub_langs: str) -> Path:
                calls.append(video_id)
                video_dir.mkdir(parents=True, exist_ok=True)
                sub_file = video_dir / f"{video_id}.en.vtt"
                sub_file.write_text("WEBVTT\n\n00:00:00.000 --> 00:00:02.000\nCached line\n", encoding="utf-8")
                return sub_file

            mgr = TranscriptManager(cache_dir=cache_dir, downloader=fake_downloader, debounce_seconds=0.0)
            url = "https://www.youtube.com/watch?v=dQw4w9WgXcQ"
            first = mgr.get_transcript(url)
            self.assertEqual(first.status, "loading")

            deadline = time.monotonic() + 2.0
            ready = first
            while time.monotonic() < deadline and ready.status == "loading":
                time.sleep(0.02)
                ready = mgr.get_transcript(url)

            self.assertEqual(ready.status, "ready")
            self.assertEqual(len(ready.cues), 1)
            self.assertEqual(ready.cues[0].text, "Cached line")
            self.assertEqual(calls, ["dQw4w9WgXcQ"])

            # A fresh manager should load directly from disk cache without downloading.
            mgr2 = TranscriptManager(cache_dir=cache_dir, downloader=fake_downloader)
            cached = mgr2.get_transcript(url)
            self.assertEqual(cached.status, "ready")
            self.assertEqual(calls, ["dQw4w9WgXcQ"])

    def test_manager_loads_local_sidecar(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            media = Path(tmp) / "lesson.mp4"
            media.write_bytes(b"")
            sidecar = Path(tmp) / "lesson.vtt"
            sidecar.write_text("WEBVTT\n\n00:00:01.000 --> 00:00:02.500\nLocal cue\n", encoding="utf-8")

            mgr = TranscriptManager(cache_dir=Path(tmp) / "cache")
            res = mgr.get_transcript(media.as_uri())
            self.assertEqual(res.status, "ready")
            self.assertEqual(res.source, "local")
            self.assertEqual(res.cues[0].text, "Local cue")

    def test_download_youtube_subtitles_cookies_from_browser(self) -> None:
        self.assertEqual(cookies_browser_from_player("firefox"), "firefox")
        self.assertEqual(cookies_browser_from_player("google-chrome"), "chrome")
        self.assertIsNone(cookies_browser_from_player("vlc"))
        self.assertIsNone(cookies_browser_from_player(None))

        with tempfile.TemporaryDirectory() as tmp:
            video_dir = Path(tmp)
            seen_cmds: list[list[str]] = []

            def fake_run(cmd: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
                seen_cmds.append(cmd)
                return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

            with (
                patch("immerse.transcript.shutil.which", return_value="/usr/bin/yt-dlp"),
                patch("immerse.transcript.subprocess.run", side_effect=fake_run),
            ):
                download_youtube_subtitles(
                    url="https://www.youtube.com/watch?v=dQw4w9WgXcQ",
                    video_id="dQw4w9WgXcQ",
                    video_dir=video_dir,
                    sub_langs="en.*,en",
                    cookies_browser="firefox",
                )
                download_youtube_subtitles(
                    url="https://www.youtube.com/watch?v=dQw4w9WgXcQ",
                    video_id="dQw4w9WgXcQ",
                    video_dir=video_dir,
                    sub_langs="en.*,en",
                )

            self.assertEqual(len(seen_cmds), 2)
            idx = seen_cmds[0].index("--cookies-from-browser")
            self.assertEqual(seen_cmds[0][idx + 1], "firefox")
            lang_idx = seen_cmds[0].index("--sub-langs")
            self.assertEqual(seen_cmds[0][lang_idx + 1], "en")
            self.assertNotIn("--cookies-from-browser", seen_cmds[1])

    def test_manager_forwards_detected_browser_from_player(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            seen_browsers: list[str | None] = []

            def fake_downloader(
                url: str,
                video_id: str,
                video_dir: Path,
                sub_langs: str,
                cookies_browser: str | None = None,
            ) -> Path:
                seen_browsers.append(cookies_browser)
                video_dir.mkdir(parents=True, exist_ok=True)
                sub_file = video_dir / f"{video_id}.en.vtt"
                sub_file.write_text("WEBVTT\n\n00:00:00.000 --> 00:00:02.000\nLine\n", encoding="utf-8")
                return sub_file

            mgr = TranscriptManager(
                cache_dir=Path(tmp),
                downloader=fake_downloader,
                debounce_seconds=0.0,
            )
            url = "https://www.youtube.com/watch?v=dQw4w9WgXcQ"
            mgr.get_transcript(url, player="chromium")
            deadline = time.monotonic() + 2.0
            while time.monotonic() < deadline and mgr.get_transcript(url, player="chromium").status == "loading":
                time.sleep(0.02)
            self.assertEqual(seen_browsers, ["chromium"])

    def test_manager_debounces_youtube_downloads(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            now = [10.0]
            calls: list[str] = []

            def fake_downloader(url: str, video_id: str, video_dir: Path, sub_langs: str) -> Path:
                calls.append(video_id)
                video_dir.mkdir(parents=True, exist_ok=True)
                sub_file = video_dir / f"{video_id}.en.vtt"
                sub_file.write_text("WEBVTT\n\n00:00:00.000 --> 00:00:02.000\nDebounced\n", encoding="utf-8")
                return sub_file

            mgr = TranscriptManager(
                cache_dir=Path(tmp),
                downloader=fake_downloader,
                debounce_seconds=3.0,
                clock=lambda: now[0],
            )
            url = "https://www.youtube.com/watch?v=dQw4w9WgXcQ"
            self.assertEqual(mgr.get_transcript(url).status, "loading")
            self.assertEqual(calls, [])

            now[0] = 12.9
            self.assertEqual(mgr.get_transcript(url).status, "loading")
            self.assertEqual(calls, [])

            now[0] = 13.0
            self.assertEqual(mgr.get_transcript(url).status, "loading")

            deadline = time.monotonic() + 2.0
            while time.monotonic() < deadline and mgr.get_transcript(url).status == "loading":
                time.sleep(0.02)
            self.assertEqual(calls, ["dQw4w9WgXcQ"])
            self.assertEqual(mgr.get_transcript(url).status, "ready")

    def test_global_429_backoff_and_retry_immediately(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            now = [100.0]
            fail_next = [True]
            calls: list[str] = []

            def fake_downloader(url: str, video_id: str, video_dir: Path, sub_langs: str) -> Path:
                calls.append(video_id)
                if fail_next[0]:
                    raise RateLimitError("HTTP Error 429: Too Many Requests")
                video_dir.mkdir(parents=True, exist_ok=True)
                sub_file = video_dir / f"{video_id}.en.vtt"
                sub_file.write_text("WEBVTT\n\n00:00:00.000 --> 00:00:02.000\nRecovered\n", encoding="utf-8")
                return sub_file

            mgr = TranscriptManager(
                cache_dir=Path(tmp),
                downloader=fake_downloader,
                debounce_seconds=0.0,
                rate_limit_backoff_seconds=300.0,
                clock=lambda: now[0],
            )
            url1 = "https://www.youtube.com/watch?v=dQw4w9WgXcQ"
            url2 = "https://www.youtube.com/watch?v=abcDEF12345"

            mgr.get_transcript(url1)
            deadline = time.monotonic() + 2.0
            while time.monotonic() < deadline and mgr.get_transcript(url1).status == "loading":
                time.sleep(0.02)

            # Global 429 backoff blocks other videos too.
            now[0] = 110.0
            blocked = mgr.get_transcript(url2)
            self.assertEqual(blocked.status, "error")
            self.assertEqual(blocked.retry_after, 290)
            self.assertEqual(calls, ["dQw4w9WgXcQ"])

            # "Try immediately" clears backoff and downloads right away.
            fail_next[0] = False
            mgr.retry_transcript(url2)
            deadline = time.monotonic() + 2.0
            while time.monotonic() < deadline and mgr.get_transcript(url2).status == "loading":
                time.sleep(0.02)
            self.assertEqual(mgr.get_transcript(url2).status, "ready")
            self.assertEqual(calls, ["dQw4w9WgXcQ", "abcDEF12345"])


if __name__ == "__main__":
    unittest.main()
