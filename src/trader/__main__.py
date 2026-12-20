"""Run the dashboard, and optionally nightly research jobs."""

from __future__ import annotations

import argparse
import os

import uvicorn

from trader.config import get_settings
from trader.db import init_db
from trader.interfaces.app import create_app
from trader.logging_setup import setup_logging
from trader.ops.scheduler import nightly, refresh_instruments


def main() -> None:
    setup_logging()
    init_db()
    parser = argparse.ArgumentParser(description="Intraday Zerodha trader")
    parser.add_argument("command", nargs="?", default="serve", choices=["serve", "nightly", "instruments"])
    args = parser.parse_args()
    if args.command == "nightly":
        print(nightly())
        return
    if args.command == "instruments":
        print(refresh_instruments())
        return
    settings = get_settings()
    on_render = bool(os.getenv("RENDER"))
    host = "0.0.0.0" if on_render else settings.env.dashboard_host
    port = int(os.getenv("PORT") or settings.env.dashboard_port)
    uvicorn.run(
        create_app(),
        host=host,
        port=port,
        log_level="info",
        proxy_headers=True,
        forwarded_allow_ips="*",
    )


if __name__ == "__main__":
    main()
