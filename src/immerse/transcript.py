"""Transcript parsing (VTT/SRT) and YouTube yt-dlp caching."""

from __future__ import annotations

import html
import math
import re
import shutil
import subprocess
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Callable
from urllib.parse import parse_qs, unquote, urlparse

from immerse.config import (
    DEFAULT_DEBOUNCE_SECONDS,
    DEFAULT_RATE_LIMIT_BACKOFF_SECONDS,
    DEFAULT_SUB_LANGS,
    normalize_sub_lang,
)

_TIMESTAMP_RE = re.compile(
    r"(?:(\d+):)?(\d{1,2}):(\d{2})[.,](\d{3})"
)
_TAG_RE = re.compile(r"<[^>]+>")
_WHITESPACE_RE = re.compile(r"\s+")
_VIDEO_ID_RE = re.compile(r"^[A-Za-z0-9_-]{6,32}$")

_YOUTUBE_HOSTS = {
    "youtube.com",
    "www.youtube.com",
    "m.youtube.com",
    "music.youtube.com",
    "youtu.be",
    "www.youtu.be",
}

_SUPPORTED_COOKIE_BROWSERS = frozenset({
    "brave",
    "chrome",
    "chromium",
    "edge",
    "firefox",
    "opera",
    "safari",
    "vivaldi",
    "whale",
})

_BROWSER_ALIASES = {
    "google-chrome": "chrome",
    "microsoft-edge": "edge",
}


def cookies_browser_from_player(player: str | None) -> str | None:
    """Map an MPRIS player name to a yt-dlp --cookies-from-browser name if supported."""
    if not player:
        return None
    normalized = player.strip().lower()
    candidate = _BROWSER_ALIASES.get(normalized, normalized)
    return candidate if candidate in _SUPPORTED_COOKIE_BROWSERS else None


@dataclass(frozen=True)
class TranscriptCue:
    """A single timed transcript segment."""

    start: float
    end: float
    text: str


@dataclass(frozen=True)
class TranscriptResult:
    """Current transcript state for a media URL."""

    status: str  # "idle" | "loading" | "ready" | "unavailable" | "error"
    cues: tuple[TranscriptCue, ...] = ()
    video_id: str | None = None
    source: str | None = None
    error: str | None = None
    retry_after: int | None = None


class RateLimitError(RuntimeError):
    """Raised when yt-dlp fails due to HTTP 429 rate limiting."""


def _is_rate_limit_message(message: str) -> bool:
    lowered = message.lower()
    return "429" in lowered or "too many requests" in lowered


def extract_youtube_id(url: str | None) -> str | None:
    """Extract the YouTube video ID from a URL, or return None if not YouTube."""
    if not url:
        return None
    try:
        parsed = urlparse(url.strip())
    except ValueError:
        return None

    host = (parsed.hostname or "").lower()
    if host not in _YOUTUBE_HOSTS:
        return None

    candidate: str | None = None
    if host.endswith("youtu.be"):
        parts = [p for p in parsed.path.split("/") if p]
        if parts:
            candidate = parts[0]
    else:
        parts = [p for p in parsed.path.split("/") if p]
        if parsed.path == "/watch":
            candidate = parse_qs(parsed.query).get("v", [None])[0]
        elif len(parts) >= 2 and parts[0] in {"shorts", "live", "embed", "v"}:
            candidate = parts[1]

    if candidate and _VIDEO_ID_RE.match(candidate):
        return candidate
    return None


def parse_timestamp(raw: str) -> float | None:
    """Parse a VTT/SRT timestamp string into seconds."""
    match = _TIMESTAMP_RE.search(raw.strip())
    if not match:
        return None
    hours_raw, minutes_raw, seconds_raw, millis_raw = match.groups()
    hours = int(hours_raw) if hours_raw is not None else 0
    minutes = int(minutes_raw)
    seconds = int(seconds_raw)
    millis = int(millis_raw)
    return hours * 3600 + minutes * 60 + seconds + millis / 1000.0


def _clean_cue_lines(lines: list[str]) -> list[str]:
    cleaned: list[str] = []
    for line in lines:
        stripped = _TAG_RE.sub("", line)
        unescaped = html.unescape(stripped)
        normalized = _WHITESPACE_RE.sub(" ", unescaped).strip()
        if normalized:
            cleaned.append(normalized)
    return cleaned


def _deduplicate_cues(raw_cues: list[tuple[float, float, list[str]]]) -> list[TranscriptCue]:
    """Normalize and deduplicate rolling/overlapping subtitle cues."""
    result: list[TranscriptCue] = []
    prev_lines: list[str] = []

    for start, end, lines in raw_cues:
        if not lines:
            continue

        # YouTube auto-captions often repeat the previous cue's final line at the top.
        deduped_lines = list(lines)
        if prev_lines and len(deduped_lines) > 1 and deduped_lines[0] == prev_lines[-1]:
            deduped_lines = deduped_lines[1:]

        text = " ".join(deduped_lines).strip()
        prev_lines = lines
        if not text:
            continue

        if result and result[-1].text == text:
            last = result[-1]
            result[-1] = TranscriptCue(
                start=last.start,
                end=max(last.end, end),
                text=last.text,
            )
            continue

        # Skip ultra-short transition cues whose text is already the previous cue's suffix.
        if (end - start) < 0.08 and result and result[-1].text.endswith(text):
            continue

        result.append(TranscriptCue(start=start, end=max(start, end), text=text))

    return result


def parse_subtitles(content: str) -> list[TranscriptCue]:
    """Parse WebVTT or SRT subtitle text into deduplicated TranscriptCue items."""
    normalized = content.replace("\r\n", "\n").replace("\r", "\n").lstrip("\ufeff")
    blocks = re.split(r"\n{2,}", normalized)
    raw_cues: list[tuple[float, float, list[str]]] = []

    for block in blocks:
        lines = [line for line in block.split("\n") if line.strip()]
        if not lines:
            continue

        header = lines[0].strip()
        if header.startswith(("WEBVTT", "NOTE", "STYLE", "REGION")):
            continue

        timing_idx = None
        for idx, line in enumerate(lines):
            if "-->" in line:
                timing_idx = idx
                break

        if timing_idx is None:
            continue

        timing_line = lines[timing_idx]
        left, _, right = timing_line.partition("-->")
        start = parse_timestamp(left)
        end = parse_timestamp(right)
        if start is None or end is None:
            continue

        cue_lines = _clean_cue_lines(lines[timing_idx + 1 :])
        if cue_lines:
            raw_cues.append((start, end, cue_lines))

    return _deduplicate_cues(raw_cues)


def _find_cached_subtitle(video_dir: Path) -> Path | None:
    if not video_dir.is_dir():
        return None
    for ext in ("*.vtt", "*.srt"):
        matches = sorted(video_dir.glob(ext))
        if matches:
            return matches[0]
    return None


def _find_local_sidecar(url: str) -> Path | None:
    parsed = urlparse(url)
    if parsed.scheme != "file":
        return None
    media_path = Path(unquote(parsed.path))
    if not media_path.exists():
        return None

    parent = media_path.parent
    stem = media_path.stem
    for suffix in (".vtt", ".srt"):
        direct = media_path.with_suffix(suffix)
        if direct.is_file():
            return direct
    for pattern in (f"{stem}.*.vtt", f"{stem}.*.srt"):
        matches = sorted(parent.glob(pattern))
        if matches:
            return matches[0]
    return None


DownloaderFn = Callable[[str, str, Path, str], Path | None]


def download_youtube_subtitles(
    url: str,
    video_id: str,
    video_dir: Path,
    sub_langs: str,
    cookies_browser: str | None = None,
) -> Path | None:
    """Download subtitles for a YouTube video into video_dir using yt-dlp."""
    if shutil.which("yt-dlp") is None:
        raise RuntimeError("yt-dlp not found in PATH")

    video_dir.mkdir(parents=True, exist_ok=True)
    output_template = str(video_dir / "%(id)s.%(ext)s")
    sub_lang = normalize_sub_lang(sub_langs)
    cmd = ["yt-dlp"]
    if cookies_browser:
        cmd.extend(["--cookies-from-browser", cookies_browser])
    cmd.extend([
        "--no-playlist",
        "--skip-download",
        "--write-subs",
        "--write-auto-subs",
        "--sub-format",
        "vtt/srt/best",
        "--sub-langs",
        sub_lang,
        "--output",
        output_template,
        url,
    ])
    proc = subprocess.run(
        cmd,
        capture_output=True,
        text=True,
        timeout=30.0,
        check=False,
    )
    cached = _find_cached_subtitle(video_dir)
    if cached is not None:
        return cached
    if proc.returncode != 0:
        err = (proc.stderr or proc.stdout or "").strip()
        msg = err.splitlines()[-1] if err else f"yt-dlp exited with {proc.returncode}"
        if _is_rate_limit_message(err):
            raise RateLimitError(msg)
        raise RuntimeError(msg)
    return None


class TranscriptManager:
    """Manages transcript lookup, background YouTube downloads, and in-memory caching."""

    def __init__(
        self,
        cache_dir: Path,
        sub_langs: str = DEFAULT_SUB_LANGS,
        downloader: DownloaderFn | None = None,
        debounce_seconds: float = DEFAULT_DEBOUNCE_SECONDS,
        rate_limit_backoff_seconds: float = DEFAULT_RATE_LIMIT_BACKOFF_SECONDS,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._cache_dir = cache_dir
        self._sub_langs = normalize_sub_lang(sub_langs)
        self._downloader = downloader or download_youtube_subtitles
        self._debounce_seconds = max(0.0, float(debounce_seconds))
        self._rate_limit_backoff_seconds = max(0.0, float(rate_limit_backoff_seconds))
        self._clock = clock
        self._lock = threading.Lock()
        self._results: dict[str, TranscriptResult] = {}
        self._in_flight: set[str] = set()
        self._pending_since: dict[str, float] = {}
        self._last_seen_video_id: str | None = None
        self._backoff_until: float = 0.0

    def retry_transcript(self, url: str | None, *, player: str | None = None) -> TranscriptResult:
        """Clear backoff/error state and immediately trigger a transcript fetch."""
        return self.get_transcript(url, player=player, force=True)

    def get_transcript(
        self,
        url: str | None,
        *,
        player: str | None = None,
        force: bool = False,
    ) -> TranscriptResult:
        """Return the transcript state for url, starting a background download if needed."""
        if not url:
            with self._lock:
                self._last_seen_video_id = None
                self._pending_since.clear()
            return TranscriptResult(status="idle")

        video_id = extract_youtube_id(url)
        if video_id is None:
            with self._lock:
                self._last_seen_video_id = None
                self._pending_since.clear()
            return self._get_local_transcript(url)

        now = self._clock()
        with self._lock:
            if force:
                self._backoff_until = 0.0
                self._results.pop(video_id, None)
                self._pending_since.pop(video_id, None)
            else:
                cached_mem = self._results.get(video_id)
                if cached_mem is not None:
                    return cached_mem

        video_dir = self._cache_dir / video_id
        disk_file = _find_cached_subtitle(video_dir)
        if disk_file is not None:
            result = self._load_file(disk_file, video_id=video_id, source="cache")
            with self._lock:
                self._results[video_id] = result
            return result

        with self._lock:
            now = self._clock()
            if not force and now < self._backoff_until:
                remaining = max(1, math.ceil(self._backoff_until - now))
                return TranscriptResult(
                    status="error",
                    video_id=video_id,
                    source="youtube",
                    error=f"YouTube rate limit (429); retrying in {remaining}s",
                    retry_after=remaining,
                )

            if video_id in self._in_flight:
                return TranscriptResult(status="loading", video_id=video_id, source="youtube")

            if not force and self._debounce_seconds > 0:
                if self._last_seen_video_id != video_id:
                    self._pending_since.clear()
                    self._last_seen_video_id = video_id
                started = self._pending_since.setdefault(video_id, now)
                if now - started < self._debounce_seconds:
                    return TranscriptResult(status="loading", video_id=video_id, source="youtube")

            self._pending_since.pop(video_id, None)
            self._last_seen_video_id = video_id
            self._in_flight.add(video_id)
            cookies_browser = cookies_browser_from_player(player)
            thread = threading.Thread(
                target=self._fetch_youtube,
                args=(url, video_id, video_dir, cookies_browser),
                daemon=True,
            )
            thread.start()

        return TranscriptResult(status="loading", video_id=video_id, source="youtube")

    def _get_local_transcript(self, url: str) -> TranscriptResult:
        sidecar = _find_local_sidecar(url)
        if sidecar is None:
            return TranscriptResult(
                status="unavailable",
                error="No transcript available for current media",
            )
        return self._load_file(sidecar, video_id=None, source="local")

    def _load_file(self, path: Path, video_id: str | None, source: str) -> TranscriptResult:
        try:
            content = path.read_text(encoding="utf-8", errors="replace")
            cues = tuple(parse_subtitles(content))
        except OSError as exc:
            return TranscriptResult(status="error", video_id=video_id, error=str(exc))

        if not cues:
            return TranscriptResult(
                status="unavailable",
                video_id=video_id,
                source=source,
                error="Subtitle file contained no cues",
            )
        return TranscriptResult(
            status="ready",
            cues=cues,
            video_id=video_id,
            source=source,
        )

    def _fetch_youtube(
        self,
        url: str,
        video_id: str,
        video_dir: Path,
        cookies_browser: str | None = None,
    ) -> None:
        result: TranscriptResult | None = None
        try:
            if cookies_browser:
                sub_path = self._downloader(
                    url, video_id, video_dir, self._sub_langs, cookies_browser=cookies_browser
                )
            else:
                sub_path = self._downloader(url, video_id, video_dir, self._sub_langs)
            if sub_path is None:
                result = TranscriptResult(
                    status="unavailable",
                    video_id=video_id,
                    source="youtube",
                    error="No subtitles found for this YouTube video",
                )
            else:
                result = self._load_file(sub_path, video_id=video_id, source="youtube")
        except Exception as exc:  # noqa: BLE001
            if isinstance(exc, RateLimitError) or _is_rate_limit_message(str(exc)):
                with self._lock:
                    if self._rate_limit_backoff_seconds > 0:
                        self._backoff_until = max(
                            self._backoff_until,
                            self._clock() + self._rate_limit_backoff_seconds,
                        )
                    else:
                        result = TranscriptResult(
                            status="error",
                            video_id=video_id,
                            source="youtube",
                            error=str(exc),
                        )
            else:
                result = TranscriptResult(
                    status="error",
                    video_id=video_id,
                    source="youtube",
                    error=str(exc),
                )

        with self._lock:
            if result is not None:
                self._results[video_id] = result
            self._in_flight.discard(video_id)
