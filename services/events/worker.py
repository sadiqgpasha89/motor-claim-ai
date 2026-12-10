"""Stand-alone relay process: `python -m services.events.worker`. Run one or more next to the API; leases keep them safe."""
from __future__ import annotations

import asyncio
import logging
import signal

from packages.config import get_settings
from services.claims.db import SessionLocal, init_db
from services.events.relay import run_forever


async def _main() -> None:
    logging.basicConfig(level=get_settings().log_level)
    init_db()
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        loop.add_signal_handler(sig, stop.set)
    await run_forever(SessionLocal, interval_seconds=get_settings().relay_interval_seconds, stop=stop)


if __name__ == "__main__":
    asyncio.run(_main())
