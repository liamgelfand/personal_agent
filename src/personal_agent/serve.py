"""Server process entry point (started by the supervisor in personal_agent.main)."""

import logging

import uvicorn

from .config import load_config


def run() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    config = load_config()
    # Local only unless remote access is explicitly enabled; the server can edit your repos.
    host = config.remote.host if config.remote.enabled else "127.0.0.1"
    # Chat messages carry their attachments as base64 (up to 24 MB of files, ~32 MB encoded); the
    # default 16 MB WebSocket limit would drop the connection on a large PDF.
    uvicorn.run("personal_agent.server:app", host=host, port=config.port, ws_max_size=40 * 1024 * 1024)


if __name__ == "__main__":
    run()
