import unittest
from typing import Any

from immerse.mpris import DbusMprisBackend, parse_mpris_properties, read_media_state, seek_media, toggle_play_pause


class FakeMprisBackend:
    def __init__(self, players: dict[str, dict[str, Any]] | None = None) -> None:
        self.players = players or {}
        self.set_positions: list[tuple[str, str, int]] = []
        self.seek_offsets: list[tuple[str, int]] = []
        self.play_pauses: list[str] = []
        self.fail_set_position = False

    def list_players(self) -> list[str]:
        return list(self.players.keys())

    def get_player_properties(self, bus_name: str) -> dict[str, Any]:
        return self.players[bus_name]

    def set_position(self, bus_name: str, track_id: str, position_us: int) -> None:
        if self.fail_set_position:
            raise TimeoutError("SetPosition not supported")
        self.set_positions.append((bus_name, track_id, position_us))

    def seek_offset(self, bus_name: str, offset_us: int) -> None:
        self.seek_offsets.append((bus_name, offset_us))

    def play_pause(self, bus_name: str) -> None:
        self.play_pauses.append(bus_name)


class MprisTests(unittest.TestCase):
    def test_parse_mpris_properties_with_variants(self) -> None:
        raw_props = {
            "PlaybackStatus": ("s", "Playing"),
            "Position": ("x", 12_500_000),
            "Metadata": (
                "a{sv}",
                {
                    "xesam:url": ("s", "https://www.youtube.com/watch?v=dQw4w9WgXcQ"),
                    "xesam:title": ("s", "My Video"),
                    "mpris:length": ("x", 180_000_000),
                },
            ),
        }
        state = parse_mpris_properties("org.mpris.MediaPlayer2.firefox.instance_1_2", raw_props)
        self.assertEqual(state.status, "playing")
        self.assertAlmostEqual(state.position, 12.5)
        self.assertEqual(state.url, "https://www.youtube.com/watch?v=dQw4w9WgXcQ")
        self.assertEqual(state.title, "My Video")
        self.assertAlmostEqual(state.duration or 0.0, 180.0)
        self.assertEqual(state.player, "firefox")

    def test_read_media_state_prefers_playing_player(self) -> None:
        backend = FakeMprisBackend(
            {
                "org.mpris.MediaPlayer2.vlc": {
                    "PlaybackStatus": ("s", "Paused"),
                    "Position": ("x", 1_000_000),
                    "Metadata": ("a{sv}", {"xesam:title": ("s", "Paused Track")}),
                },
                "org.mpris.MediaPlayer2.firefox.instance_1": {
                    "PlaybackStatus": ("s", "Playing"),
                    "Position": ("x", 5_000_000),
                    "Metadata": ("a{sv}", {"xesam:title": ("s", "Active Video")}),
                },
            }
        )
        state = read_media_state(backend=backend)
        self.assertEqual(state.status, "playing")
        self.assertEqual(state.player, "firefox")
        self.assertEqual(state.title, "Active Video")

    def test_read_media_state_no_players(self) -> None:
        state = read_media_state(backend=FakeMprisBackend())
        self.assertEqual(state.status, "idle")
        self.assertIsNone(state.error)

    def test_seek_media_uses_set_position_and_clamps_negative(self) -> None:
        backend = FakeMprisBackend(
            {
                "org.mpris.MediaPlayer2.firefox": {
                    "PlaybackStatus": ("s", "Playing"),
                    "Position": ("x", 5_000_000),
                    "Metadata": ("a{sv}", {"mpris:trackid": ("o", "/org/mpris/track/1")}),
                }
            }
        )
        self.assertTrue(seek_media(-5.0, backend=backend))
        self.assertEqual(
            backend.set_positions,
            [("org.mpris.MediaPlayer2.firefox", "/org/mpris/track/1", 0)],
        )

    def test_seek_media_falls_back_to_seek_offset(self) -> None:
        backend = FakeMprisBackend(
            {
                "org.mpris.MediaPlayer2.vlc": {
                    "PlaybackStatus": ("s", "Playing"),
                    "Position": ("x", 10_000_000),
                    "Metadata": ("a{sv}", {"mpris:trackid": ("o", "/org/mpris/track/1")}),
                }
            }
        )
        backend.fail_set_position = True
        self.assertTrue(seek_media(15.5, backend=backend))
        self.assertEqual(backend.seek_offsets, [("org.mpris.MediaPlayer2.vlc", 5_500_000)])

    def test_toggle_play_pause(self) -> None:
        backend = FakeMprisBackend(
            {
                "org.mpris.MediaPlayer2.firefox": {
                    "PlaybackStatus": ("s", "Playing"),
                    "Position": ("x", 0),
                    "Metadata": ("a{sv}", {}),
                }
            }
        )
        self.assertTrue(toggle_play_pause(backend=backend))
        self.assertEqual(backend.play_pauses, ["org.mpris.MediaPlayer2.firefox"])
        self.assertFalse(toggle_play_pause(backend=FakeMprisBackend()))

    def test_dbus_backend_always_reads_position_property(self) -> None:
        from jeepney import new_method_return

        class FakeConn:
            def __init__(self) -> None:
                self.members: list[str] = []

            def send_and_get_reply(self, msg: Any, timeout: float | None = None) -> Any:
                member = msg.header.fields.get(3)  # HeaderFields.member
                self.members.append(member)
                if member == "GetAll":
                    return new_method_return(msg, "a{sv}", [{"PlaybackStatus": ("s", "Playing"), "Position": ("x", 0)}])
                if member == "Get":
                    return new_method_return(msg, "v", [("x", 42_000_000)])
                raise AssertionError(f"Unexpected member {member}")

        conn = FakeConn()
        props = DbusMprisBackend(conn).get_player_properties("org.mpris.MediaPlayer2.firefox")
        self.assertEqual(conn.members, ["GetAll", "Get"])
        state = parse_mpris_properties("org.mpris.MediaPlayer2.firefox", props)
        self.assertAlmostEqual(state.position, 42.0)


if __name__ == "__main__":
    unittest.main()
