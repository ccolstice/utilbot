"""Keep Render liveness independent of a Turso quota outage during startup."""
import asyncio
import logging


async def wait_for_storage(server, backend, initialize, restore=None):
    delay = 30
    initialized = False
    while True:
        try:
            if not initialized:
                await asyncio.to_thread(initialize)
                initialized = True
            if restore:
                await restore()
            server.status = "starting"
            return
        except Exception as exc:
            message = str(exc).lower()
            quota = any(s in message for s in (
                "sql read operations are forbidden", "sql write operations are forbidden",
                "reads are blocked", "writes are blocked",
            ))
            transient = isinstance(exc, (ConnectionError, TimeoutError)) or any(
                s in message for s in ("turso transport failed", "turso http status 429",
                                       "turso http status 502", "turso http status 503",
                                       "turso http status 504", "database is locked")
            )
            if backend != "turso" or not (quota or transient):
                raise
            server.status = "database_blocked" if quota else "database_unavailable"
            seconds = 900 if quota else delay
            logging.error("Turso startup %s (%s). Polling paused. Retrying in %ds",
                          server.status, type(exc).__name__, seconds)
            await asyncio.sleep(seconds)
            delay = min(delay * 2, 900)
