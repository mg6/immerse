"""Configuration and XDG directory resolution for immerse."""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 8787
DEFAULT_SUB_LANGS = "en"
DEFAULT_DEBOUNCE_SECONDS = 3.0
DEFAULT_RATE_LIMIT_BACKOFF_SECONDS = 300.0


def normalize_sub_lang(raw: str) -> str:
    """Reduce a subtitle language specification to a single language code."""
    first = raw.split(",", 1)[0].strip()
    if first.endswith(".*"):
        first = first[:-2].strip()
    return first or DEFAULT_SUB_LANGS


def _xdg_dir(env_var: str, default_relative: str) -> Path:
    raw = os.environ.get(env_var, "").strip()
    base = Path(raw).expanduser() if raw else Path.home() / default_relative
    return base / "immerse"


def _parse_non_negative_float(env_var: str, default: float) -> float:
    raw = os.environ.get(env_var, "").strip()
    if not raw:
        return default
    try:
        value = float(raw)
    except ValueError as exc:
        raise ValueError(f"Invalid {env_var} value: {raw!r}") from exc
    if value < 0:
        raise ValueError(f"{env_var} must be >= 0, got {value}")
    return value


@dataclass(frozen=True)
class Config:
    """Runtime configuration derived from environment variables."""

    host: str
    port: int
    data_dir: Path
    cache_dir: Path
    sub_langs: str
    debounce_seconds: float = DEFAULT_DEBOUNCE_SECONDS
    rate_limit_backoff_seconds: float = DEFAULT_RATE_LIMIT_BACKOFF_SECONDS

    @property
    def transcripts_cache_dir(self) -> Path:
        """Directory where downloaded or parsed transcripts are cached."""
        return self.cache_dir / "transcripts"

    def ensure_dirs(self) -> None:
        """Create XDG data and cache directories if they do not exist."""
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.cache_dir.mkdir(parents=True, exist_ok=True)
        self.transcripts_cache_dir.mkdir(parents=True, exist_ok=True)


def load_config() -> Config:
    """Load configuration from environment variables with XDG defaults."""
    raw_port = os.environ.get("IMMERSE_PORT", "").strip()
    if raw_port:
        try:
            port = int(raw_port)
        except ValueError as exc:
            raise ValueError(f"Invalid IMMERSE_PORT value: {raw_port!r}") from exc
        if not (1 <= port <= 65535):
            raise ValueError(f"IMMERSE_PORT must be between 1 and 65535, got {port}")
    else:
        port = DEFAULT_PORT

    host = os.environ.get("IMMERSE_HOST", "").strip() or DEFAULT_HOST
    sub_langs = normalize_sub_lang(os.environ.get("IMMERSE_SUB_LANGS", ""))
    debounce_seconds = _parse_non_negative_float(
        "IMMERSE_DEBOUNCE_SECONDS",
        DEFAULT_DEBOUNCE_SECONDS,
    )
    rate_limit_backoff_seconds = _parse_non_negative_float(
        "IMMERSE_RATE_LIMIT_BACKOFF_SECONDS",
        DEFAULT_RATE_LIMIT_BACKOFF_SECONDS,
    )

    return Config(
        host=host,
        port=port,
        data_dir=_xdg_dir("XDG_DATA_HOME", ".local/share"),
        cache_dir=_xdg_dir("XDG_CACHE_HOME", ".cache"),
        sub_langs=sub_langs,
        debounce_seconds=debounce_seconds,
        rate_limit_backoff_seconds=rate_limit_backoff_seconds,
    )
