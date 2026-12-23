"""python -m airanis_harness: serve the harness with the configuration of harness.toml / AIRANIS_*."""
import logging
import os

import uvicorn

from . import config
from .app import create_app


def main() -> None:
    logging.basicConfig(level=os.environ.get("AIRANIS_LOG_LEVEL", "INFO"),
                        format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    cfg = config.load()
    try:
        app = create_app(cfg)
    except config.MissingToken as exc:
        raise SystemExit(f"airanis_harness: {exc}")
    uvicorn.run(app, host=cfg.host, port=cfg.port, log_level="warning")


if __name__ == "__main__":
    main()
