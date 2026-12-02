"""MPRIS media inspection and seeking directly over D-Bus."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Protocol

from jeepney import DBus, DBusAddress, DBusErrorResponse, Properties, new_method_call
from jeepney.io.blocking import DBusConnection, open_dbus_connection
from jeepney.wrappers import unwrap_msg

MPRIS_PREFIX = "org.mpris.MediaPlayer2."
MPRIS_OBJECT_PATH = "/org/mpris/MediaPlayer2"
MPRIS_PLAYER_INTERFACE = "org.mpris.MediaPlayer2.Player"
DBUS_TIMEOUT = 2.0

_STATUS_PRIORITY = {
    "playing": 0,
    "paused": 1,
    "stopped": 2,
}


@dataclass(frozen=True)
class MediaState:
    """Snapshot of the active MPRIS media player state."""

    status: str = "idle"
    url: str | None = None
    title: str | None = None
    position: float = 0.0
    duration: float | None = None
    player: str | None = None
    error: str | None = None


class MprisBackend(Protocol):
    """Abstraction over D-Bus calls for MPRIS2 players."""

    def list_players(self) -> list[str]: ...

    def get_player_properties(self, bus_name: str) -> dict[str, Any]: ...

    def set_position(self, bus_name: str, track_id: str, position_us: int) -> None: ...

    def seek_offset(self, bus_name: str, offset_us: int) -> None: ...

    def play_pause(self, bus_name: str) -> None: ...


def _unwrap_variant(value: Any) -> Any:
    """Unwrap jeepney D-Bus variant tuples `(signature, value)` recursively."""
    if isinstance(value, tuple) and len(value) == 2 and isinstance(value[0], str):
        return _unwrap_variant(value[1])
    if isinstance(value, dict):
        return {k: _unwrap_variant(v) for k, v in value.items()}
    return value


def _player_name_from_bus(bus_name: str) -> str | None:
    suffix = bus_name.removeprefix(MPRIS_PREFIX)
    name = suffix.split(".", 1)[0].strip()
    return name or None


def _microseconds_to_seconds(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    if value < 0:
        return None
    return float(value) / 1_000_000.0


def parse_mpris_properties(bus_name: str, raw_props: dict[str, Any]) -> MediaState:
    """Convert raw MPRIS2 Player D-Bus properties into a MediaState."""
    props = _unwrap_variant(raw_props)
    raw_status = props.get("PlaybackStatus")
    status = raw_status.strip().lower() if isinstance(raw_status, str) and raw_status.strip() else "idle"

    metadata = props.get("Metadata")
    if not isinstance(metadata, dict):
        metadata = {}

    raw_url = metadata.get("xesam:url")
    url = raw_url.strip() if isinstance(raw_url, str) and raw_url.strip() else None

    raw_title = metadata.get("xesam:title")
    title = raw_title.strip() if isinstance(raw_title, str) and raw_title.strip() else None

    position = _microseconds_to_seconds(props.get("Position")) or 0.0
    duration = _microseconds_to_seconds(metadata.get("mpris:length"))
    player = _player_name_from_bus(bus_name)

    return MediaState(
        status=status,
        url=url,
        title=title,
        position=position,
        duration=duration,
        player=player,
    )


class DbusMprisBackend:
    """Synchronous D-Bus MPRIS2 backend using jeepney."""

    def __init__(self, conn: DBusConnection) -> None:
        self._conn = conn

    def _call(self, msg: Any) -> Any:
        reply = self._conn.send_and_get_reply(msg, timeout=DBUS_TIMEOUT)
        return unwrap_msg(reply)

    def list_players(self) -> list[str]:
        (names,) = self._call(DBus().ListNames())
        return [name for name in names if isinstance(name, str) and name.startswith(MPRIS_PREFIX)]

    def get_player_properties(self, bus_name: str) -> dict[str, Any]:
        player_addr = DBusAddress(
            MPRIS_OBJECT_PATH,
            bus_name=bus_name,
            interface=MPRIS_PLAYER_INTERFACE,
        )
        props_iface = Properties(player_addr)
        (props,) = self._call(props_iface.get_all())
        try:
            (pos,) = self._call(props_iface.get("Position"))
            pos_val = _unwrap_variant(pos)
            if isinstance(pos_val, (int, float)) and not isinstance(pos_val, bool):
                if pos_val > 0 or "Position" not in props:
                    props["Position"] = pos
        except (DBusErrorResponse, TimeoutError, OSError):
            pass
        return props

    def set_position(self, bus_name: str, track_id: str, position_us: int) -> None:
        player_addr = DBusAddress(
            MPRIS_OBJECT_PATH,
            bus_name=bus_name,
            interface=MPRIS_PLAYER_INTERFACE,
        )
        self._call(new_method_call(player_addr, "SetPosition", "ox", (track_id, position_us)))

    def seek_offset(self, bus_name: str, offset_us: int) -> None:
        player_addr = DBusAddress(
            MPRIS_OBJECT_PATH,
            bus_name=bus_name,
            interface=MPRIS_PLAYER_INTERFACE,
        )
        self._call(new_method_call(player_addr, "Seek", "x", (offset_us,)))

    def play_pause(self, bus_name: str) -> None:
        player_addr = DBusAddress(
            MPRIS_OBJECT_PATH,
            bus_name=bus_name,
            interface=MPRIS_PLAYER_INTERFACE,
        )
        self._call(new_method_call(player_addr, "PlayPause"))


def _select_active_player(
    backend: MprisBackend,
) -> tuple[str, dict[str, Any], MediaState] | None:
    best: tuple[int, str, dict[str, Any], MediaState] | None = None
    for bus_name in backend.list_players():
        try:
            raw_props = backend.get_player_properties(bus_name)
        except (DBusErrorResponse, TimeoutError, OSError):
            continue
        state = parse_mpris_properties(bus_name, raw_props)
        priority = _STATUS_PRIORITY.get(state.status, 3)
        if best is None or priority < best[0]:
            best = (priority, bus_name, raw_props, state)
            if priority == 0:
                break

    if best is None:
        return None
    return best[1], best[2], best[3]


def read_media_state(backend: MprisBackend | None = None) -> MediaState:
    """Read current media URL, title, status, and position from MPRIS over D-Bus."""
    try:
        if backend is not None:
            selected = _select_active_player(backend)
            return selected[2] if selected is not None else MediaState(status="idle")

        with open_dbus_connection(bus="SESSION") as conn:
            selected = _select_active_player(DbusMprisBackend(conn))
            return selected[2] if selected is not None else MediaState(status="idle")
    except (DBusErrorResponse, TimeoutError, OSError, ValueError) as exc:
        return MediaState(status="idle", error=str(exc))


def _seek_with_backend(backend: MprisBackend, position_seconds: float) -> bool:
    selected = _select_active_player(backend)
    if selected is None:
        return False

    bus_name, raw_props, state = selected
    props = _unwrap_variant(raw_props)
    metadata = props.get("Metadata")
    track_id = metadata.get("mpris:trackid") if isinstance(metadata, dict) else None

    target_us = int(round(max(0.0, float(position_seconds)) * 1_000_000))

    if isinstance(track_id, str) and track_id:
        try:
            backend.set_position(bus_name, track_id, target_us)
            return True
        except (DBusErrorResponse, TimeoutError, OSError):
            pass

    current_us = int(round(state.position * 1_000_000))
    try:
        backend.seek_offset(bus_name, target_us - current_us)
        return True
    except (DBusErrorResponse, TimeoutError, OSError):
        return False


def seek_media(position_seconds: float, backend: MprisBackend | None = None) -> bool:
    """Seek the active MPRIS player to the given position in seconds over D-Bus."""
    try:
        if backend is not None:
            return _seek_with_backend(backend, position_seconds)

        with open_dbus_connection(bus="SESSION") as conn:
            return _seek_with_backend(DbusMprisBackend(conn), position_seconds)
    except (DBusErrorResponse, TimeoutError, OSError, ValueError):
        return False


def _play_pause_with_backend(backend: MprisBackend) -> bool:
    selected = _select_active_player(backend)
    if selected is None:
        return False
    bus_name = selected[0]
    try:
        backend.play_pause(bus_name)
        return True
    except (DBusErrorResponse, TimeoutError, OSError):
        return False


def toggle_play_pause(backend: MprisBackend | None = None) -> bool:
    """Toggle play/pause on the active MPRIS player over D-Bus."""
    try:
        if backend is not None:
            return _play_pause_with_backend(backend)

        with open_dbus_connection(bus="SESSION") as conn:
            return _play_pause_with_backend(DbusMprisBackend(conn))
    except (DBusErrorResponse, TimeoutError, OSError, ValueError):
        return False
