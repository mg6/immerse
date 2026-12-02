"""Flask application and JSON API for immerse."""

from __future__ import annotations

import math
import threading
import time
from dataclasses import asdict, replace
from http import HTTPStatus
from typing import Any, Callable

from flask import Flask, Response, jsonify, request

from immerse.config import Config, load_config
from immerse.mpris import MediaState, read_media_state, seek_media, toggle_play_pause
from immerse.transcript import TranscriptManager

MediaReader = Callable[[], MediaState]
MediaSeeker = Callable[[float], bool]
MediaPlayPauser = Callable[[], bool]


class PositionTracker:
    """Keeps playback position running smoothly across D-Bus reads and seeks."""

    def __init__(self, clock: Callable[[], float] = time.monotonic) -> None:
        self._clock = clock
        self._lock = threading.Lock()
        self._last_url: str | None = None
        self._last_player: str | None = None
        self._last_status: str = "idle"
        self._last_dbus_pos: float = 0.0
        self._tracked_pos: float = 0.0
        self._last_time: float = clock()
        self._last_seek_time: float = -1e9
        self._last_seek_pos: float = 0.0

    def update(self, media: MediaState) -> MediaState:
        now = self._clock()
        with self._lock:
            if media.url != self._last_url or media.player != self._last_player:
                self._last_url = media.url
                self._last_player = media.player
                self._last_status = media.status
                self._last_dbus_pos = media.position
                self._tracked_pos = media.position
                self._last_time = now
                self._last_seek_time = -1e9
                return media

            elapsed = max(0.0, now - self._last_time)
            if self._last_status == "playing" and media.status == "playing":
                self._tracked_pos += elapsed

            dbus_changed = abs(media.position - self._last_dbus_pos) > 0.05
            just_seeked = (now - self._last_seek_time) < 1.5
            is_seek_zero_glitch = just_seeked and media.position == 0.0 and self._last_seek_pos > 1.0

            if dbus_changed and not is_seek_zero_glitch:
                self._tracked_pos = media.position
            elif media.position > 0.0 and self._tracked_pos == 0.0 and not just_seeked:
                self._tracked_pos = media.position

            if media.duration is not None and media.duration >= 0:
                self._tracked_pos = min(self._tracked_pos, media.duration)
            self._tracked_pos = max(0.0, self._tracked_pos)

            self._last_dbus_pos = media.position
            self._last_status = media.status
            self._last_time = now
            return replace(media, position=self._tracked_pos)

    def on_seek(self, position: float) -> None:
        now = self._clock()
        with self._lock:
            target = max(0.0, float(position))
            self._tracked_pos = target
            self._last_time = now
            self._last_seek_time = now
            self._last_seek_pos = target


class AppState:
    """Shared application state for Flask route handlers."""

    def __init__(
        self,
        config: Config,
        transcript_manager: TranscriptManager | None = None,
        media_reader: MediaReader = read_media_state,
        media_seeker: MediaSeeker = seek_media,
        media_play_pauser: MediaPlayPauser = toggle_play_pause,
        position_tracker: PositionTracker | None = None,
    ) -> None:
        self.config = config
        self.transcript_manager = transcript_manager or TranscriptManager(
            cache_dir=config.transcripts_cache_dir,
            sub_langs=config.sub_langs,
            debounce_seconds=config.debounce_seconds,
            rate_limit_backoff_seconds=config.rate_limit_backoff_seconds,
        )
        self.media_reader = media_reader
        self.media_seeker = media_seeker
        self.media_play_pauser = media_play_pauser
        self.position_tracker = position_tracker or PositionTracker()

    def read_media_state(self) -> MediaState:
        return self.position_tracker.update(self.media_reader())

    def seek_media(self, position: float) -> bool:
        if not self.media_seeker(position):
            return False
        self.position_tracker.on_seek(position)
        return True

    def toggle_play_pause(self) -> bool:
        return self.media_play_pauser()


def _serialize_transcript(transcript: Any) -> dict[str, Any]:
    return {
        "status": transcript.status,
        "video_id": transcript.video_id,
        "source": transcript.source,
        "error": transcript.error,
        "retry_after": transcript.retry_after,
        "cues": [asdict(cue) for cue in transcript.cues],
    }


def _json_error(status: HTTPStatus, message: str, **extra: Any) -> tuple[Response, int]:
    payload: dict[str, Any] = {"error": message, **extra}
    resp = jsonify(payload)
    resp.headers["Cache-Control"] = "no-store"
    return resp, int(status)


def create_app(app_state: AppState | None = None) -> Flask:
    """Create and configure the Flask application for immerse."""
    if app_state is None:
        config = load_config()
        config.ensure_dirs()
        app_state = AppState(config=config)

    app = Flask(__name__, static_folder="static", static_url_path="/static")
    app.extensions["immerse"] = app_state

    @app.get("/")
    @app.get("/index.html")
    def index() -> Response:
        return app.send_static_file("index.html")

    @app.get("/api/media")
    def api_media() -> Response:
        media = app_state.read_media_state()
        resp = jsonify({"media": asdict(media)})
        resp.headers["Cache-Control"] = "no-store"
        return resp

    @app.get("/api/transcript")
    def api_transcript() -> Response:
        url = request.args.get("url")
        player = request.args.get("player")
        if url is None:
            media = app_state.media_reader()
            url = media.url
            player = media.player
        transcript = app_state.transcript_manager.get_transcript(url, player=player)
        resp = jsonify({"transcript": _serialize_transcript(transcript)})
        resp.headers["Cache-Control"] = "no-store"
        return resp

    @app.get("/api/state")
    def api_state() -> Response:
        media = app_state.read_media_state()
        transcript = app_state.transcript_manager.get_transcript(media.url, player=media.player)
        payload = {
            "media": asdict(media),
            "transcript": _serialize_transcript(transcript),
        }
        resp = jsonify(payload)
        resp.headers["Cache-Control"] = "no-store"
        return resp

    @app.post("/api/transcript/retry")
    def api_transcript_retry() -> tuple[Response, int] | Response:
        media = app_state.media_reader()
        if not media.url:
            return _json_error(HTTPStatus.BAD_REQUEST, "No active media URL", ok=False)
        transcript = app_state.transcript_manager.retry_transcript(media.url, player=media.player)
        resp = jsonify({"ok": True, "transcript": _serialize_transcript(transcript)})
        resp.headers["Cache-Control"] = "no-store"
        return resp

    @app.post("/api/seek")
    def api_seek() -> tuple[Response, int] | Response:
        data = request.get_json(silent=True)
        if not isinstance(data, dict) or "position" not in data:
            return _json_error(HTTPStatus.BAD_REQUEST, 'Expected JSON {"position": number}')

        raw_pos = data["position"]
        if isinstance(raw_pos, bool):
            return _json_error(HTTPStatus.BAD_REQUEST, 'Expected JSON {"position": number}')

        try:
            pos = float(raw_pos)
        except (TypeError, ValueError):
            return _json_error(HTTPStatus.BAD_REQUEST, 'Expected JSON {"position": number}')

        if not math.isfinite(pos) or pos < 0:
            return _json_error(
                HTTPStatus.BAD_REQUEST,
                "Position must be a non-negative finite number",
            )

        if not app_state.seek_media(pos):
            return _json_error(
                HTTPStatus.BAD_GATEWAY,
                "Failed to seek active media player",
                ok=False,
            )

        resp = jsonify({"ok": True, "position": pos})
        resp.headers["Cache-Control"] = "no-store"
        return resp

    @app.post("/api/play-pause")
    def api_play_pause() -> tuple[Response, int] | Response:
        if not app_state.toggle_play_pause():
            return _json_error(
                HTTPStatus.BAD_GATEWAY,
                "Failed to toggle playback on active media player",
                ok=False,
            )
        resp = jsonify({"ok": True})
        resp.headers["Cache-Control"] = "no-store"
        return resp

    return app
