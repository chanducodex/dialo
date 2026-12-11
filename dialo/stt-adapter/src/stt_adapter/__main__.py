"""Entry point: `python -m stt_adapter` (also the `dialo-stt-adapter` script)."""

from __future__ import annotations

import logging
import os
import sys

import uvicorn

from .app import create_app
from .config import ConfigError, Settings


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
    try:
        settings = Settings.from_env(os.environ)
    except ConfigError as exc:
        print(f"stt-adapter: refusing to start: {exc}", file=sys.stderr)
        raise SystemExit(2) from None
    app = create_app(settings)
    # log_config=None leaves uvicorn's loggers to the root handler above, so one format and one place.
    uvicorn.run(app, host=settings.host, port=settings.port, log_config=None, server_header=False, proxy_headers=False)


if __name__ == "__main__":
    main()
