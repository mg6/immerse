"""CLI entrypoint for the `immerse` command."""

from __future__ import annotations

import logging
import sys

from werkzeug.serving import make_server

from immerse.config import load_config
from immerse.server import AppState, create_app


def main() -> int:
    """Start the immerse Flask server."""
    try:
        config = load_config()
    except ValueError as exc:
        print(f"immerse: {exc}", file=sys.stderr)
        return 2

    config.ensure_dirs()
    app_state = AppState(config=config)
    app = create_app(app_state)

    # Suppress noisy per-poll access logs from Werkzeug.
    logging.getLogger("werkzeug").setLevel(logging.WARNING)

    server = make_server(config.host, config.port, app, threaded=True)
    url = f"http://{config.host}:{config.port}"
    print(f"immerse listening on {url}")
    print(f"  data:  {config.data_dir}")
    print(f"  cache: {config.cache_dir}")

    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nShutting down...")
    finally:
        server.server_close()

    return 0
