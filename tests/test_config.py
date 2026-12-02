import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from immerse.config import DEFAULT_PORT, load_config


class ConfigTests(unittest.TestCase):
    def test_defaults_and_xdg_dirs(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            env = {
                "XDG_DATA_HOME": f"{tmp}/data",
                "XDG_CACHE_HOME": f"{tmp}/cache",
            }
            with patch.dict(os.environ, env, clear=True):
                cfg = load_config()
                self.assertEqual(cfg.port, DEFAULT_PORT)
                self.assertEqual(cfg.host, "127.0.0.1")
                self.assertEqual(cfg.data_dir, Path(tmp) / "data" / "immerse")
                self.assertEqual(cfg.cache_dir, Path(tmp) / "cache" / "immerse")
                cfg.ensure_dirs()
                self.assertTrue(cfg.data_dir.is_dir())
                self.assertTrue(cfg.cache_dir.is_dir())
                self.assertTrue(cfg.transcripts_cache_dir.is_dir())

    def test_custom_port(self) -> None:
        with patch.dict(os.environ, {"IMMERSE_PORT": "9090"}, clear=True):
            cfg = load_config()
            self.assertEqual(cfg.port, 9090)

    def test_invalid_port_raises(self) -> None:
        for bad in ("abc", "0", "70000"):
            with patch.dict(os.environ, {"IMMERSE_PORT": bad}, clear=True):
                with self.assertRaises(ValueError):
                    load_config()

    def test_sub_langs_limited_to_single_code(self) -> None:
        with patch.dict(os.environ, {"IMMERSE_SUB_LANGS": "en.*,en"}, clear=True):
            self.assertEqual(load_config().sub_langs, "en")
        with patch.dict(os.environ, {"IMMERSE_SUB_LANGS": "ja,en"}, clear=True):
            self.assertEqual(load_config().sub_langs, "ja")

    def test_debounce_and_backoff_config(self) -> None:
        with patch.dict(os.environ, {}, clear=True):
            cfg = load_config()
            self.assertEqual(cfg.debounce_seconds, 3.0)
            self.assertEqual(cfg.rate_limit_backoff_seconds, 300.0)

        with patch.dict(
            os.environ,
            {
                "IMMERSE_DEBOUNCE_SECONDS": "1.5",
                "IMMERSE_RATE_LIMIT_BACKOFF_SECONDS": "120",
            },
            clear=True,
        ):
            cfg = load_config()
            self.assertEqual(cfg.debounce_seconds, 1.5)
            self.assertEqual(cfg.rate_limit_backoff_seconds, 120.0)

        with patch.dict(os.environ, {"IMMERSE_RATE_LIMIT_BACKOFF_SECONDS": "-5"}, clear=True):
            with self.assertRaises(ValueError):
                load_config()


if __name__ == "__main__":
    unittest.main()
