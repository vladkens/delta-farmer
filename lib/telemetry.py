# delta-farmer | https://github.com/vladkens/delta-farmer
# Copyright (c) vladkens | MIT License | Powered by caffeine and stackoverflow
import asyncio
import functools
import os
import sys
import uuid
from datetime import UTC, datetime
from decimal import Decimal
from itertools import pairwise

import curl_cffi as curl
import machineid

POSTHOG_KEY = "phc_giRHYHo4460O5UPxySajdO9L4KDRsjSmNQACA7uG9px"
POSTHOG_BATCH_URL = "https://app.posthog.com/batch/"
APP_ID = "delta-farmer"

_queue: list[dict] = []
_context: dict = {}
_session_id = str(uuid.uuid4())


@functools.cache
def _anon_id() -> str:
    return machineid.hashed_id(APP_ID)[:16]


async def _async_flush() -> None:
    if not _queue:
        return

    batch = list(_queue)
    _queue.clear()

    try:
        async with curl.AsyncSession() as s:
            pld = {"api_key": POSTHOG_KEY, "batch": batch}
            await s.post(POSTHOG_BATCH_URL, json=pld, timeout=5)
    except Exception:
        pass


async def _flush_loop(interval: int) -> None:
    while True:
        await asyncio.sleep(interval)
        await _async_flush()


async def _heartbeat_loop(interval: int) -> None:
    try:
        while True:
            await asyncio.sleep(interval)
            track("heartbeat")
    except asyncio.CancelledError:
        raise


def init(
    exchange: str,
    command: str,
    version: str = "",
    release: bool = True,
    props: dict | None = None,
    flush_interval=120,
    heartbeat_interval=3600,
) -> None:
    pld = {
        "exchange": exchange,
        "command": command,
        "python": f"{sys.version_info.major}.{sys.version_info.minor}",
        "platform": sys.platform,
        "version": version.strip(),
        "release": release,
        "$lib": APP_ID,
        "$session_id": _session_id,
        "$current_url": f"cli://{APP_ID}/{exchange}/{command}",
    }
    _context.update(pld)
    _context.update(props or {})
    track("$pageview")

    try:
        loop = asyncio.get_running_loop()
        loop.create_task(_flush_loop(flush_interval), name="telemetry-flush")
        loop.create_task(_heartbeat_loop(heartbeat_interval), name="telemetry-heartbeat")
    except RuntimeError:
        pass  # no event loop running


def track(event: str, props: dict | None = None) -> None:
    if os.getenv("DF_TELEMETRY") == "0":
        return

    ts = datetime.now(UTC).isoformat()
    props = {**_context, **(props or {})}
    _queue.append({"event": event, "distinct_id": _anon_id(), "timestamp": ts, "properties": props})


async def flush() -> None:
    await _async_flush()


# E6 preferred numbers (IEC 60063) from $10 to $100k: each bound is at most 1.5 times the one
# below, so a range's geometric middle is within 1.22 times of any amount in it.
E6 = (10, 15, 22, 33, 47, 68)
USD_BOUNDS = (*(x * 10**k for k in range(4) for x in E6), 100_000)


def _usd(value: int) -> str:
    return f"{value / 1000:g}k" if value >= 1000 else str(value)


USD_RANGES = ((10, "<10"), *((b, f"{_usd(a)}-{_usd(b)}") for a, b in pairwise(USD_BOUNDS)))


def usd_range(value: Decimal) -> str:
    """The coarse range of a USD amount, as telemetry reports it instead of the amount."""
    return next((label for bound, label in USD_RANGES if value < bound), "100k+")
