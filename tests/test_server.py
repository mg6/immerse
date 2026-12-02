import tempfile
import unittest
from pathlib import Path

from immerse.config import Config
from immerse.mpris import MediaState
from immerse.server import AppState, create_app
from immerse.transcript import TranscriptManager


class ServerTests(unittest.TestCase):
    def _make_client(
        self,
        tmp_dir: str,
        seeks: list[float] | None = None,
        seek_result: bool = True,
    ):
        root = Path(tmp_dir)
        cfg = Config(
            host="127.0.0.1",
            port=0,
            data_dir=root / "data",
            cache_dir=root / "cache",
            sub_langs="en.*,en",
        )
        cfg.ensure_dirs()

        video_dir = cfg.transcripts_cache_dir / "dQw4w9WgXcQ"
        video_dir.mkdir(parents=True)
        (video_dir / "dQw4w9WgXcQ.en.vtt").write_text(
            "WEBVTT\n\n00:00:01.000 --> 00:00:04.000\nHello from test\n",
            encoding="utf-8",
        )

        recorded_seeks = seeks if seeks is not None else []
        app_state = AppState(
            config=cfg,
            transcript_manager=TranscriptManager(cache_dir=cfg.transcripts_cache_dir),
            media_reader=lambda: MediaState(
                status="playing",
                url="https://www.youtube.com/watch?v=dQw4w9WgXcQ",
                title="Test Video",
                position=2.0,
                duration=10.0,
            ),
            media_seeker=lambda pos: (recorded_seeks.append(pos) or seek_result),
        )
        app = create_app(app_state)
        return app.test_client()

    def test_index_state_and_seek(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            seeks: list[float] = []
            client = self._make_client(tmp, seeks=seeks)

            with client.get("/") as resp:
                self.assertEqual(resp.status_code, 200)
                self.assertIn("immerse", resp.get_data(as_text=True))

            with client.get("/index.html") as resp:
                self.assertEqual(resp.status_code, 200)
                self.assertIn("immerse", resp.get_data(as_text=True))

            resp = client.get("/api/media")
            self.assertEqual(resp.status_code, 200)
            self.assertEqual(resp.headers.get("Cache-Control"), "no-store")
            media_data = resp.get_json()
            self.assertEqual(media_data["media"]["title"], "Test Video")
            self.assertAlmostEqual(media_data["media"]["position"], 2.0)
            self.assertNotIn("transcript", media_data)

            resp = client.get("/api/transcript")
            self.assertEqual(resp.status_code, 200)
            self.assertEqual(resp.headers.get("Cache-Control"), "no-store")
            tx_data = resp.get_json()
            self.assertEqual(tx_data["transcript"]["status"], "ready")
            self.assertEqual(tx_data["transcript"]["cues"][0]["text"], "Hello from test")
            self.assertNotIn("media", tx_data)

            resp = client.get("/api/state")
            self.assertEqual(resp.status_code, 200)
            self.assertEqual(resp.headers.get("Cache-Control"), "no-store")
            data = resp.get_json()
            self.assertEqual(data["media"]["title"], "Test Video")
            self.assertEqual(data["transcript"]["status"], "ready")
            self.assertEqual(data["transcript"]["cues"][0]["text"], "Hello from test")

            resp = client.post("/api/seek", json={"position": 3.5})
            self.assertEqual(resp.status_code, 200)
            self.assertEqual(resp.get_json(), {"ok": True, "position": 3.5})
            self.assertEqual(seeks, [3.5])

            resp = client.post("/api/seek", json={"position": -1})
            self.assertEqual(resp.status_code, 400)

            resp = client.post("/api/seek", json={"position": True})
            self.assertEqual(resp.status_code, 400)

            resp = client.post("/api/seek", data="not-json", content_type="application/json")
            self.assertEqual(resp.status_code, 400)

            resp = client.post("/api/transcript/retry")
            self.assertEqual(resp.status_code, 200)
            retry_data = resp.get_json()
            self.assertTrue(retry_data["ok"])
            self.assertEqual(retry_data["transcript"]["status"], "ready")

    def test_seek_failure_returns_bad_gateway(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            client = self._make_client(tmp, seek_result=False)
            resp = client.post("/api/seek", json={"position": 1.0})
            self.assertEqual(resp.status_code, 502)
            self.assertEqual(resp.get_json()["ok"], False)

    def test_reads_position_from_mpris_and_caches_duration(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg = Config(
                host="127.0.0.1",
                port=0,
                data_dir=root / "data",
                cache_dir=root / "cache",
                sub_langs="en",
            )
            cfg.ensure_dirs()
            current_state = [
                MediaState(
                    status="playing",
                    url="https://www.youtube.com/watch?v=dQw4w9WgXcQ",
                    title="Test Video",
                    position=12.5,
                    duration=120.0,
                    player="firefox",
                )
            ]

            now = [100.0]
            app_state = AppState(
                config=cfg,
                transcript_manager=TranscriptManager(cache_dir=cfg.transcripts_cache_dir),
                media_reader=lambda: current_state[0],
                media_seeker=lambda pos: True,
                clock=lambda: now[0],
            )
            client = create_app(app_state).test_client()

            first = client.get("/api/media").get_json()["media"]
            self.assertAlmostEqual(first["position"], 12.5)
            self.assertAlmostEqual(first["duration"], 120.0)

            # Next read has updated position and missing duration -> uses new position & cached duration.
            now[0] = 102.0
            current_state[0] = MediaState(
                status="playing",
                url="https://www.youtube.com/watch?v=dQw4w9WgXcQ",
                title="Test Video",
                position=15.25,
                duration=None,
                player="firefox",
            )
            second = client.get("/api/media").get_json()["media"]
            self.assertAlmostEqual(second["position"], 15.25)
            self.assertAlmostEqual(second["duration"], 120.0)

            # External seek causes MPRIS to report 0.0 while playing -> keep running instead of jumping to 0.
            now[0] = 104.0
            current_state[0] = MediaState(
                status="playing",
                url="https://www.youtube.com/watch?v=dQw4w9WgXcQ",
                title="Test Video",
                position=0.0,
                duration=None,
                player="firefox",
            )
            third = client.get("/api/media").get_json()["media"]
            self.assertAlmostEqual(third["position"], 17.25)
            self.assertAlmostEqual(third["duration"], 120.0)

    def test_play_pause_endpoint(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg = Config(
                host="127.0.0.1",
                port=0,
                data_dir=root / "data",
                cache_dir=root / "cache",
                sub_langs="en",
            )
            cfg.ensure_dirs()
            toggled: list[bool] = []
            result = [True]

            app_state = AppState(
                config=cfg,
                transcript_manager=TranscriptManager(cache_dir=cfg.transcripts_cache_dir),
                media_reader=lambda: MediaState(status="playing"),
                media_seeker=lambda pos: True,
                media_play_pauser=lambda: (toggled.append(True) or result[0]),
            )
            client = create_app(app_state).test_client()

            resp = client.post("/api/play-pause")
            self.assertEqual(resp.status_code, 200)
            self.assertEqual(resp.get_json(), {"ok": True})
            self.assertEqual(len(toggled), 1)

            result[0] = False
            resp = client.post("/api/play-pause")
            self.assertEqual(resp.status_code, 502)
            self.assertEqual(resp.get_json()["ok"], False)


if __name__ == "__main__":
    unittest.main()
