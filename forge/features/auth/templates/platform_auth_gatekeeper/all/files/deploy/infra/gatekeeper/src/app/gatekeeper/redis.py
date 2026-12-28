# src/app/gatekeeper/redis.py
"""
Resilient async Redis client with automatic in-memory fallback.

When Redis is unavailable (at startup or during operation), all
operations transparently fall back to an in-memory store.  A background
``asyncio`` task retries the Redis connection with **exponential backoff**.
Once Redis recovers, subsequent operations use the live connection again.

Each switch to the in-memory store increments
``gatekeeper_redis_fallback_total`` (a failed connection at startup, or the
first failed operation on any path, the rate limiter's pipeline included);
each recovery increments ``gatekeeper_redis_reconnections_total``.

The connection pool is bounded and every operation has a timeout. Overload is
not an outage: a pool with no free connection, or an operation that times out
less than ``outage_after`` seconds after the first timeout since Redis last
answered, raises :class:`RedisBusy` (answered 503) and keeps the live store.
Only a refused or lost connection, or timeouts that go on for ``outage_after``
seconds with no answer and no gap of that long between them, switch to the
in-memory store. A pooled connection the server closed, or one idle for more
than a second that fails a ``PING``, is replaced before use (a restarted or
rescheduled server); a command is never sent twice.

State another replica must read never goes to the in-memory store: a sign-in's
state, sessions, delegation grants, API keys, the own-organization lock and the
tenant routes use :attr:`ResilientRedis.shared`, whose operations raise
:class:`RedisUnavailable` (answered 503) while Redis is down. Rate-limit
counters and caches keep the fallback.

Public API
----------
:func:`init_redis`  — call once at startup (ASGI lifespan).
:func:`close_redis` — call once at shutdown.
:func:`get_redis`   — obtain the active client (``ResilientRedis`` or test stub).
:func:`set_redis`   — inject a replacement client (used in tests).
"""

from __future__ import annotations

import asyncio
import builtins
import logging
import time
from collections.abc import AsyncIterator
from typing import Any

import redis.asyncio as redis

from app.gatekeeper.config import get_settings
from app.gatekeeper.metrics import REDIS_FALLBACK_EVENTS, REDIS_RECONNECTIONS
from app.middleware.log_redaction import redact_url

logger = logging.getLogger(__name__)

# Errors that signal a Redis connectivity problem.
_RECONNECT_ERRORS = (
    redis.ConnectionError,
    redis.TimeoutError,
    ConnectionRefusedError,
    OSError,
)


class RedisBusy(Exception):
    """Redis is reachable but this process cannot get an answer in time: no
    free pooled connection, or a timed-out operation. The request is refused
    (503) instead of switching every session to the in-memory store."""


class RedisUnavailable(Exception):
    """Redis is down and the operation keeps state another replica must read.
    The request is refused (503) instead of reading or writing this process's
    memory, where the other replicas cannot see it."""


# A connection idle this long is pinged before use, for a server that vanished
# without closing it; Redis cannot come back faster.
_IDLE_CHECK_SECONDS = 1


class _BoundedPool(redis.BlockingConnectionPool):
    """A pool whose exhaustion raises :class:`RedisBusy`, not the
    ``ConnectionError`` that would read as an outage, and that replaces a
    connection Redis closed before handing it out."""

    async def get_connection(self, *args: Any, **kwargs: Any) -> Any:
        try:
            return await super().get_connection(*args, **kwargs)
        except redis.ConnectionError as exc:
            if isinstance(exc.__cause__, TimeoutError):
                raise RedisBusy("no free Redis connection") from exc
            raise

    async def ensure_connection(self, connection: Any) -> None:
        await super().ensure_connection(connection)
        try:
            # redis-py skips this check while maintenance notifications are on
            # (their default): a connection the server closed reads as EOF here.
            if await connection.can_read():
                raise redis.ConnectionError("connection closed or not ready")
            await connection.check_health()
        except (redis.ConnectionError, redis.TimeoutError, OSError):
            await connection.disconnect()
            await connection.connect()


def _open_client(
    url: str,
    *,
    max_connections: int,
    pool_timeout: float,
    socket_timeout: float,
    connect_timeout: float,
) -> Any:
    pool = _BoundedPool.from_url(
        url,
        max_connections=max_connections,
        timeout=pool_timeout,
        socket_timeout=socket_timeout,
        socket_connect_timeout=connect_timeout,
        decode_responses=True,
        health_check_interval=_IDLE_CHECK_SECONDS,
    )
    return redis.Redis.from_pool(pool)


# ╔═══════════════════════════════════════════════════════════════════════════╗
# ║  In-Memory Store                                                        ║
# ╚═══════════════════════════════════════════════════════════════════════════╝


class InMemoryStore:
    """
    Async in-memory key-value store that implements the Redis API subset
    used by the Gatekeeper (``get``, ``getdel``, ``set``, ``delete``,
    ``incr``, ``expire``, ``sadd``, ``smembers``, ``srem``, ``pipeline``).
    """

    def __init__(self) -> None:
        self._data: dict[str, str] = {}
        self._expiry: dict[str, float] = {}
        self._sets: dict[str, set[str]] = {}

    # -- Expiry bookkeeping -----------------------------------------------

    def _evict_if_expired(self, key: str) -> bool:
        """Remove *key* if its TTL has elapsed.  Returns ``True`` if evicted."""
        if key in self._expiry and time.time() > self._expiry[key]:
            self._data.pop(key, None)
            self._expiry.pop(key, None)
            return True
        return False

    # -- String commands --------------------------------------------------

    async def get(self, key: str) -> str | None:
        self._evict_if_expired(key)
        return self._data.get(key)

    async def getdel(self, key: str) -> str | None:
        """GETDEL key — atomically return the value and delete the key.

        Returns ``None`` (and deletes nothing) when the key is absent or has
        already expired. Mirrors Redis ``GETDEL`` so callers get true
        single-use semantics without a get-then-delete TOCTOU window.
        """
        self._evict_if_expired(key)
        value = self._data.pop(key, None)
        if value is not None:
            self._expiry.pop(key, None)
        return value

    async def set(self, key: str, value: str, **kwargs: Any) -> bool | None:  # noqa: A003
        """SET with ``ex``, ``nx`` (only if absent) and ``xx`` (only if present).

        Returns ``True`` when written and ``None`` when ``nx``/``xx`` refused,
        as redis-py does.
        """
        self._evict_if_expired(key)
        if (kwargs.get("nx") and key in self._data) or (
            kwargs.get("xx") and key not in self._data
        ):
            return None
        self._data[key] = value
        self._expiry.pop(key, None)
        ex = kwargs.get("ex")
        if ex is not None:
            self._expiry[key] = time.time() + int(ex)
        return True

    async def setex(self, key: str, seconds: int, value: str) -> None:
        """SET key value EX seconds — atomic set-with-expiry."""
        self._data[key] = value
        self._expiry[key] = time.time() + int(seconds)

    async def mget(self, *keys: str) -> list[str | None]:
        out: list[str | None] = []
        for key in keys:
            self._evict_if_expired(key)
            out.append(self._data.get(key))
        return out

    async def ttl(self, key: str) -> int:
        """Return TTL in seconds. -2 = no key, -1 = no expiry, else seconds."""
        if self._evict_if_expired(key) or key not in self._data:
            return -2
        if key not in self._expiry:
            return -1
        remaining = int(self._expiry[key] - time.time())
        return max(0, remaining)

    async def delete(self, *keys: str) -> int:
        count = 0
        for key in keys:
            if self._data.pop(key, None) is not None:
                self._expiry.pop(key, None)
                count += 1
        return count

    async def delete_if_equals(self, key: str, value: str) -> int:
        """Delete *key* only while it holds *value*; returns 1 if deleted, else 0."""
        self._evict_if_expired(key)
        if self._data.get(key) != value:
            return 0
        del self._data[key]
        self._expiry.pop(key, None)
        return 1

    async def incr(self, key: str) -> int:
        self._evict_if_expired(key)
        val = int(self._data.get(key, 0)) + 1
        self._data[key] = str(val)
        return val

    async def expire(self, key: str, seconds: int) -> bool:
        if key in self._data:
            self._expiry[key] = time.time() + seconds
            return True
        return False

    async def scan_iter(
        self, match: str | None = None, count: int = 100
    ) -> AsyncIterator[str]:  # noqa: ARG002 — count is advisory
        """Iterate over keys matching *match* (glob pattern, ``*`` only)."""
        import fnmatch

        for key in list(self._data.keys()):
            if self._evict_if_expired(key):
                continue
            if match is None or fnmatch.fnmatch(key, match):
                yield key

    # -- Set commands -----------------------------------------------------

    async def sadd(self, key: str, *members: str) -> int:
        if key not in self._sets:
            self._sets[key] = set()
        before = len(self._sets[key])
        self._sets[key].update(members)
        return len(self._sets[key]) - before

    async def smembers(self, key: str) -> builtins.set[str]:
        return builtins.set(self._sets.get(key, builtins.set()))

    async def srem(self, key: str, *members: str) -> int:
        if key not in self._sets:
            return 0
        before = len(self._sets[key])
        self._sets[key] -= set(members)
        return before - len(self._sets[key])

    # -- Pipeline ---------------------------------------------------------

    def pipeline(self, transaction: bool = False) -> InMemoryPipeline:
        return InMemoryPipeline(self)

    # -- Lifecycle --------------------------------------------------------

    async def ping(self) -> bool:
        return True

    async def aclose(self) -> None:
        self._data.clear()
        self._expiry.clear()
        self._sets.clear()


class InMemoryPipeline:
    """Batched command execution against :class:`InMemoryStore`."""

    def __init__(self, store: InMemoryStore) -> None:
        self._store = store
        self._commands: list[tuple[str, tuple[Any, ...]]] = []

    async def __aenter__(self) -> InMemoryPipeline:
        return self

    async def __aexit__(self, *exc: object) -> None:
        pass

    def incr(self, key: str) -> InMemoryPipeline:
        self._commands.append(("incr", (key,)))
        return self

    def expire(self, key: str, seconds: int) -> InMemoryPipeline:
        self._commands.append(("expire", (key, seconds)))
        return self

    def setex(self, key: str, seconds: int, value: str) -> InMemoryPipeline:
        self._commands.append(("setex", (key, seconds, value)))
        return self

    def set(  # noqa: A003 — Redis API
        self, key: str, value: str, **kwargs: Any
    ) -> InMemoryPipeline:
        self._commands.append(("set", (key, value), kwargs))  # type: ignore[arg-type]
        return self

    def delete(self, *keys: str) -> InMemoryPipeline:
        self._commands.append(("delete", keys))
        return self

    def ttl(self, key: str) -> InMemoryPipeline:
        self._commands.append(("ttl", (key,)))
        return self

    def get(self, key: str) -> InMemoryPipeline:
        self._commands.append(("get", (key,)))
        return self

    def getdel(self, key: str) -> InMemoryPipeline:
        self._commands.append(("getdel", (key,)))
        return self

    async def execute(self) -> list[Any]:
        results: list[Any] = []
        for entry in self._commands:
            cmd, args = entry[0], entry[1]
            kwargs = entry[2] if len(entry) > 2 else {}  # type: ignore[misc]
            method = getattr(self._store, cmd)
            results.append(await method(*args, **kwargs))
        self._commands.clear()
        return results


# ╔═══════════════════════════════════════════════════════════════════════════╗
# ║  Resilient Pipeline                                                     ║
# ╚═══════════════════════════════════════════════════════════════════════════╝


class ResilientPipeline:
    """
    Pipeline proxy that delegates to a live Redis pipeline when available,
    falling back to :class:`InMemoryPipeline` on connection failure.

    Commands are tracked locally so they can be **replayed** on the
    in-memory store if Redis fails mid-pipeline.
    """

    def __init__(
        self,
        manager: ResilientRedis,
        *,
        transaction: bool = False,
        fallback: bool = True,
    ) -> None:
        self._manager = manager
        self._transaction = transaction
        self._fallback = fallback
        self._redis_pipe: Any | None = None
        self._memory_pipe: InMemoryPipeline | None = None
        self._commands: list[tuple[str, tuple[Any, ...]]] = []

    async def __aenter__(self) -> ResilientPipeline:
        if self._manager.is_connected:
            try:
                assert self._manager._redis_client is not None
                self._redis_pipe = self._manager._redis_client.pipeline(
                    transaction=self._transaction
                )
                await self._redis_pipe.__aenter__()
                return self
            except _RECONNECT_ERRORS as exc:
                self._manager._on_redis_failure(exc)
                self._redis_pipe = None

        if not self._fallback:
            raise RedisUnavailable("Redis is down")
        self._memory_pipe = self._manager._memory.pipeline(self._transaction)
        await self._memory_pipe.__aenter__()
        return self

    async def __aexit__(self, *exc: object) -> None:
        if self._redis_pipe is not None:
            try:
                await self._redis_pipe.__aexit__(*exc)
            except _RECONNECT_ERRORS:
                pass
        if self._memory_pipe is not None:
            await self._memory_pipe.__aexit__(*exc)

    def incr(self, key: str) -> ResilientPipeline:
        self._commands.append(("incr", (key,)))
        if self._redis_pipe is not None:
            self._redis_pipe.incr(key)
        elif self._memory_pipe is not None:
            self._memory_pipe.incr(key)
        return self

    def expire(self, key: str, seconds: int) -> ResilientPipeline:
        self._commands.append(("expire", (key, seconds)))
        if self._redis_pipe is not None:
            self._redis_pipe.expire(key, seconds)
        elif self._memory_pipe is not None:
            self._memory_pipe.expire(key, seconds)
        return self

    def setex(self, key: str, seconds: int, value: str) -> ResilientPipeline:
        self._commands.append(("setex", (key, seconds, value)))
        if self._redis_pipe is not None:
            self._redis_pipe.setex(key, seconds, value)
        elif self._memory_pipe is not None:
            self._memory_pipe.setex(key, seconds, value)
        return self

    def set(  # noqa: A003 — Redis API
        self, key: str, value: str, **kwargs: Any
    ) -> ResilientPipeline:
        self._commands.append(("set", (key, value)))
        if self._redis_pipe is not None:
            self._redis_pipe.set(key, value, **kwargs)
        elif self._memory_pipe is not None:
            self._memory_pipe.set(key, value, **kwargs)
        return self

    def delete(self, *keys: str) -> ResilientPipeline:
        self._commands.append(("delete", keys))
        if self._redis_pipe is not None:
            self._redis_pipe.delete(*keys)
        elif self._memory_pipe is not None:
            self._memory_pipe.delete(*keys)
        return self

    def ttl(self, key: str) -> ResilientPipeline:
        self._commands.append(("ttl", (key,)))
        if self._redis_pipe is not None:
            self._redis_pipe.ttl(key)
        elif self._memory_pipe is not None:
            self._memory_pipe.ttl(key)
        return self

    def get(self, key: str) -> ResilientPipeline:
        self._commands.append(("get", (key,)))
        if self._redis_pipe is not None:
            self._redis_pipe.get(key)
        elif self._memory_pipe is not None:
            self._memory_pipe.get(key)
        return self

    def getdel(self, key: str) -> ResilientPipeline:
        self._commands.append(("getdel", (key,)))
        if self._redis_pipe is not None:
            self._redis_pipe.getdel(key)
        elif self._memory_pipe is not None:
            self._memory_pipe.getdel(key)
        return self

    async def execute(self) -> list[Any]:
        if self._redis_pipe is not None:
            try:
                result = await self._redis_pipe.execute()
            except _RECONNECT_ERRORS as exc:
                self._manager._on_redis_error(exc)
                if not self._fallback:
                    raise RedisUnavailable("Redis is down") from exc
                # Replay queued commands on the in-memory store.
                mem_pipe = self._manager._memory.pipeline()
                for cmd, args in self._commands:
                    getattr(mem_pipe, cmd)(*args)
                return await mem_pipe.execute()
            self._manager._answered()
            return result

        if self._memory_pipe is not None:
            return await self._memory_pipe.execute()

        return []


# ╔═══════════════════════════════════════════════════════════════════════════╗
# ║  ResilientRedis                                                         ║
# ╚═══════════════════════════════════════════════════════════════════════════╝


class ResilientRedis:
    """
    Drop-in async Redis client with **automatic in-memory fallback** and
    **exponential-backoff reconnection**.

    Lifecycle
    ---------
    1. :meth:`connect` attempts to reach Redis.  If unreachable, the
       in-memory store is activated and a background reconnect task starts.
    2. Every proxied operation (``get``, ``set``, ``incr``, …) tries
       Redis first.  On connection failure it switches to in-memory and
       triggers a reconnect.
    3. When the reconnect loop succeeds, subsequent operations use Redis
       again transparently.
    4. :meth:`close` cancels the background task and closes Redis.

    Parameters
    ----------
    redis_url:
        Redis connection string (e.g. ``redis://localhost:6379``).
    base_delay:
        Initial retry delay in seconds (default ``1``).
    max_delay:
        Retry delay cap in seconds (default ``5``): shared state answers 503
        until the loop finds Redis again.
    max_connections, pool_timeout:
        The pool's size, and how long an operation waits for a free
        connection before :class:`RedisBusy`.
    socket_timeout, connect_timeout:
        Limits of one operation and of opening a connection.
    outage_after:
        Seconds of timeouts with no answer between them, counted from the
        first, after which Redis is taken as down and the in-memory store
        takes over. A gap this long between two timeouts starts the count
        again.
    """

    def __init__(
        self,
        redis_url: str,
        *,
        base_delay: float = 1.0,
        max_delay: float = 5.0,
        max_connections: int = 36,
        pool_timeout: float = 0.5,
        socket_timeout: float = 1.0,
        connect_timeout: float = 0.5,
        outage_after: float = 5.0,
    ) -> None:
        self._redis_url = redis_url
        self._client_options = {
            "max_connections": max_connections,
            "pool_timeout": pool_timeout,
            "socket_timeout": socket_timeout,
            "connect_timeout": connect_timeout,
        }
        self._outage_after = outage_after
        self._timing_out_since: float | None = None
        self._last_timeout = 0.0
        self._redis_client: redis.Redis | None = None
        self._memory = InMemoryStore()
        self._using_redis = False
        self._reconnect_task: asyncio.Task[None] | None = None
        self._base_delay = base_delay
        self._max_delay = max_delay
        self._attempt = 0
        self._shutting_down = False
        self._shared = SharedRedis(self)

    # -- Public properties ------------------------------------------------

    @property
    def shared(self) -> SharedRedis:
        """The same client for state another replica must read: its
        operations raise :class:`RedisUnavailable` instead of using the
        in-memory store."""
        return self._shared

    @property
    def is_connected(self) -> bool:
        """``True`` when a live Redis connection is being used."""
        return self._using_redis

    @property
    def backend_name(self) -> str:
        """``"redis"`` or ``"memory"``."""
        return "redis" if self._using_redis else "memory"

    # -- Lifecycle --------------------------------------------------------

    async def connect(self) -> None:
        """
        Attempt to establish the Redis connection.

        If Redis is unreachable, silently falls back to the in-memory
        store and starts the background reconnect loop.
        """
        try:
            self._redis_client = _open_client(self._redis_url, **self._client_options)
            await self._redis_client.ping()  # type: ignore[misc]  # ty:ignore[invalid-await]
            self._using_redis = True
            self._attempt = 0
            self._answered()
            logger.info(
                "Redis connection established at %s", redact_url(self._redis_url)
            )
        except _RECONNECT_ERRORS as exc:
            logger.warning(
                "Cannot connect to Redis (%s). Using in-memory fallback.", exc
            )
            self._using_redis = False
            REDIS_FALLBACK_EVENTS.inc()
            self._schedule_reconnect()

    async def close(self) -> None:
        """Cancel the reconnect task and close all connections."""
        self._shutting_down = True
        if self._reconnect_task and not self._reconnect_task.done():
            self._reconnect_task.cancel()
            try:
                await self._reconnect_task
            except asyncio.CancelledError:
                pass
        if self._redis_client:
            try:
                await self._redis_client.aclose()
            except Exception:
                pass
            self._redis_client = None
        self._using_redis = False
        logger.info("ResilientRedis closed.")

    # -- Reconnection logic -----------------------------------------------

    def _schedule_reconnect(self) -> None:
        """Start the background reconnect loop if not already running."""
        if self._shutting_down:
            return
        if self._reconnect_task is None or self._reconnect_task.done():
            self._reconnect_task = asyncio.create_task(self._reconnect_loop())

    async def _reconnect_loop(self) -> None:
        """Background task: retry Redis with exponential backoff."""
        while not self._shutting_down and not self._using_redis:
            # A bounded exponent: 2 ** 1024 overflows a float and ends the loop.
            delay = min(self._base_delay * 2 ** min(self._attempt, 10), self._max_delay)
            logger.info(
                "Retrying Redis connection in %.1fs (attempt %d)…",
                delay,
                self._attempt + 1,
            )
            await asyncio.sleep(delay)
            if self._shutting_down:
                break
            try:
                if self._redis_client is None:
                    self._redis_client = _open_client(
                        self._redis_url, **self._client_options
                    )
                await self._redis_client.ping()  # type: ignore[misc]  # ty:ignore[invalid-await]
                self._using_redis = True
                self._attempt = 0
                self._answered()
                REDIS_RECONNECTIONS.inc()
                logger.info("Redis reconnected successfully.")
                return
            except Exception as exc:  # noqa: BLE001 — the loop must outlive any failure
                self._attempt += 1
                logger.warning(
                    "Redis reconnect attempt %d failed: %s", self._attempt, exc
                )

    def _answered(self) -> None:
        self._timing_out_since = None

    def _on_redis_error(self, exc: Exception) -> None:
        """A timeout while Redis still answers is overload: raise
        :class:`RedisBusy`. Anything else, or timeouts that go on for
        ``outage_after`` seconds with no answer, is an outage: switch to
        in-memory."""
        if isinstance(exc, redis.TimeoutError):
            now = time.monotonic()
            if self._timing_out_since is None or now - self._last_timeout >= self._outage_after:
                self._timing_out_since = now
            self._last_timeout = now
            if now - self._timing_out_since < self._outage_after:
                raise RedisBusy("Redis operation timed out") from exc
        self._on_redis_failure(exc)

    def _on_redis_failure(self, exc: Exception) -> None:
        """Switch to in-memory and trigger reconnection.

        Every proxied operation and both pipeline steps come here, so a
        switch is counted once, whichever path failed first.
        """
        if self._using_redis:
            logger.warning(
                "Redis operation failed (%s). Switching to in-memory fallback.",
                exc,
            )
            self._using_redis = False
            REDIS_FALLBACK_EVENTS.inc()
            self._schedule_reconnect()

    # -- Proxied Redis operations -----------------------------------------

    async def _exec(self, op: str, *args: Any, **kwargs: Any) -> Any:
        """Try *op* on Redis; fall back to in-memory on connection error."""
        return await self._run(op, args, kwargs, fallback=True)

    async def _run(
        self, op: str, args: tuple[Any, ...], kwargs: dict[str, Any], *, fallback: bool
    ) -> Any:
        if self._using_redis:
            try:
                result = await getattr(self._redis_client, op)(*args, **kwargs)
            except _RECONNECT_ERRORS as exc:
                self._on_redis_error(exc)
                if not fallback:
                    raise RedisUnavailable("Redis is down") from exc
            else:
                self._answered()
                return result
        if not fallback:
            raise RedisUnavailable("Redis is down")
        return await getattr(self._memory, op)(*args, **kwargs)

    async def get(self, key: str) -> str | None:
        return await self._exec("get", key)  # type: ignore[return-value]

    async def getdel(self, key: str) -> str | None:
        """GETDEL key — atomic get-and-delete (single-use semantics).

        Delegates to live Redis ``GETDEL`` when connected, falling back to
        the in-memory store's atomic ``getdel`` on connection failure.
        """
        return await self._exec("getdel", key)  # type: ignore[return-value]

    async def set(self, key: str, value: str, **kwargs: Any) -> bool | None:  # noqa: A003
        """SET; returns ``True`` when written, ``None`` when ``nx``/``xx`` refused."""
        return await self._exec("set", key, value, **kwargs)  # type: ignore[return-value]

    async def setex(self, key: str, seconds: int, value: str) -> None:
        await self._exec("setex", key, seconds, value)

    async def mget(self, *keys: str) -> list[str | None]:
        return await self._exec("mget", *keys)  # type: ignore[return-value]

    async def ttl(self, key: str) -> int:
        return await self._exec("ttl", key)  # type: ignore[return-value]

    def scan_iter(
        self, match: str | None = None, count: int = 100
    ) -> AsyncIterator[str]:
        """Iterate keys matching *match* (glob). Returns an async iterator
        that delegates to live Redis when connected, in-memory otherwise.

        Returned synchronously (not awaitable) to match the redis-py API.
        """
        if self.is_connected and self._redis_client is not None:
            try:
                return self._redis_client.scan_iter(match=match, count=count)
            except _RECONNECT_ERRORS as exc:
                self._on_redis_failure(exc)
        return self._memory.scan_iter(match=match, count=count)

    async def delete(self, *keys: str) -> int:
        return await self._exec("delete", *keys)  # type: ignore[return-value]

    async def delete_if_equals(self, key: str, value: str) -> int:
        """Delete *key* only while it holds *value*, atomically.

        On live Redis this is an optimistic transaction (``WATCH``/``MULTI``)
        on the raw client: a change between the check and the delete aborts
        it and nothing is deleted. The in-memory store does the same check on
        fallback. Returns 1 if the key was deleted, else 0.
        """
        return await self._delete_if_equals(key, value, fallback=True)

    async def _delete_if_equals(self, key: str, value: str, *, fallback: bool) -> int:
        if self._using_redis:
            try:
                async with self._redis_client.pipeline(  # type: ignore[union-attr]
                    transaction=True
                ) as pipe:
                    try:
                        await pipe.watch(key)
                        if await pipe.get(key) != value:
                            return 0
                        pipe.multi()
                        pipe.delete(key)
                        deleted = int((await pipe.execute())[0])
                        self._answered()
                        return deleted
                    except redis.WatchError:
                        return 0
            except _RECONNECT_ERRORS as exc:
                self._on_redis_error(exc)
                if not fallback:
                    raise RedisUnavailable("Redis is down") from exc
        if not fallback:
            raise RedisUnavailable("Redis is down")
        return await self._memory.delete_if_equals(key, value)

    async def incr(self, key: str) -> int:
        return await self._exec("incr", key)  # type: ignore[return-value]

    async def expire(self, key: str, seconds: int) -> bool:
        return await self._exec("expire", key, seconds)  # type: ignore[return-value]

    async def sadd(self, key: str, *members: str) -> int:
        return await self._exec("sadd", key, *members)  # type: ignore[return-value]

    async def smembers(self, key: str) -> builtins.set[str]:
        return await self._exec("smembers", key)  # type: ignore[return-value]

    async def srem(self, key: str, *members: str) -> int:
        return await self._exec("srem", key, *members)  # type: ignore[return-value]

    def pipeline(self, transaction: bool = False) -> ResilientPipeline:
        return ResilientPipeline(self, transaction=transaction)

    async def ping(self) -> bool:
        return await self._exec("ping")  # type: ignore[return-value]

    async def aclose(self) -> None:
        await self.close()


class SharedRedis:
    """:class:`ResilientRedis` for state another replica must read (a sign-in's
    state, sessions, grants, API keys, locks, tenant routes). Each operation
    raises :class:`RedisUnavailable` when Redis is down instead of using the
    in-memory store; a failure still switches the client's other users to it.
    """

    def __init__(self, manager: ResilientRedis) -> None:
        self._manager = manager

    async def _run(self, op: str, *args: Any, **kwargs: Any) -> Any:
        return await self._manager._run(op, args, kwargs, fallback=False)

    async def get(self, key: str) -> str | None:
        return await self._run("get", key)

    async def getdel(self, key: str) -> str | None:
        return await self._run("getdel", key)

    async def set(self, key: str, value: str, **kwargs: Any) -> bool | None:  # noqa: A003
        return await self._run("set", key, value, **kwargs)

    async def setex(self, key: str, seconds: int, value: str) -> None:
        await self._run("setex", key, seconds, value)

    async def mget(self, *keys: str) -> list[str | None]:
        return await self._run("mget", *keys)

    async def ttl(self, key: str) -> int:
        return await self._run("ttl", key)

    async def delete(self, *keys: str) -> int:
        return await self._run("delete", *keys)

    async def delete_if_equals(self, key: str, value: str) -> int:
        return await self._manager._delete_if_equals(key, value, fallback=False)

    async def sadd(self, key: str, *members: str) -> int:
        return await self._run("sadd", key, *members)

    async def smembers(self, key: str) -> builtins.set[str]:
        return await self._run("smembers", key)

    async def srem(self, key: str, *members: str) -> int:
        return await self._run("srem", key, *members)

    def pipeline(self, transaction: bool = False) -> ResilientPipeline:
        return ResilientPipeline(self._manager, transaction=transaction, fallback=False)


# ╔═══════════════════════════════════════════════════════════════════════════╗
# ║  Module-level API  (backward-compatible)                                ║
# ╚═══════════════════════════════════════════════════════════════════════════╝

_client: ResilientRedis | Any | None = None


async def init_redis() -> ResilientRedis:
    """
    Create (or return) the shared :class:`ResilientRedis` client.

    Called from the ASGI lifespan *startup* phase.  If Redis is
    unreachable the service still starts using in-memory persistence.
    """
    global _client
    if _client is not None:
        return _client  # type: ignore[return-value]

    cfg = get_settings()
    logger.info("Initialising Redis connection to %s …", redact_url(cfg.redis_url))
    _client = ResilientRedis(
        cfg.redis_url,
        # One connection at a time per admitted request, in both slot sets
        # (/auth and the rest), plus reconnects and probes.
        max_connections=2 * cfg.gatekeeper_max_in_flight + 4,
        pool_timeout=cfg.redis_pool_timeout_seconds,
        socket_timeout=cfg.redis_socket_timeout_seconds,
        connect_timeout=cfg.redis_connect_timeout_seconds,
        outage_after=cfg.redis_outage_after_seconds,
    )
    await _client.connect()
    return _client


async def close_redis() -> None:
    """
    Gracefully close the Redis connection pool and stop background tasks.

    Called from the ASGI lifespan *shutdown* phase.
    """
    global _client
    if _client is not None:
        if isinstance(_client, ResilientRedis):
            await _client.close()
        else:
            await _client.aclose()
        _client = None
        logger.info("Redis connection closed.")


def get_redis() -> ResilientRedis:
    """
    Return the active Redis client.

    Raises
    ------
    RuntimeError
        If called before :func:`init_redis`.
    """
    if _client is None:
        raise RuntimeError("Redis client not initialised — call init_redis() first")
    return _client  # type: ignore[return-value]


def set_redis(client: Any) -> None:
    """
    Override the module-level Redis client.

    Accepts a :class:`ResilientRedis` or ``None`` to clear. A fake client
    used in tests must be wrapped in :class:`ResilientRedis`: callers use its
    API (``delete_if_equals``), which a raw redis-py or fakeredis client lacks.
    """
    global _client
    _client = client
