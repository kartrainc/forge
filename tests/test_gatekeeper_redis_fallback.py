"""The gatekeeper's Redis wrapper counts its fallbacks and its recoveries.

``gatekeeper_redis_fallback_total`` and ``gatekeeper_redis_reconnections_total``
were defined but never incremented, so an outage of the session and rate-limit
store showed nothing. Each switch to the in-memory store now counts once
(a failed connection at startup, or the first failed operation on any path,
the rate limiter's pipeline included), and each recovery counts once.

Loads the shipped ``redis.py`` in isolation, like
tests/test_gatekeeper_release_lock.py; the rate limiter's path through
``/auth`` is exercised on a rendered gatekeeper by
``tests/runtime/gatekeeper_contract.py``.
"""

from __future__ import annotations

import asyncio
import types
from typing import Any

import pytest

from tests.test_gatekeeper_release_lock import _load_redis_module, _RedisError


@pytest.fixture
def gk_redis() -> types.ModuleType:
    # A fresh load per test: fresh stub counters.
    return _load_redis_module()


def _counts(gk_redis: Any) -> tuple[int, int]:
    return gk_redis.REDIS_FALLBACK_EVENTS.value, gk_redis.REDIS_RECONNECTIONS.value


class _DownPipeline:
    def __init__(self) -> None:
        self.commands: list[tuple[str, ...]] = []

    async def __aenter__(self) -> _DownPipeline:
        return self

    async def __aexit__(self, *exc: object) -> None:
        return None

    def incr(self, key: str) -> None:
        self.commands.append(("incr", key))

    def expire(self, key: str, seconds: int) -> None:
        self.commands.append(("expire", key, str(seconds)))

    async def execute(self) -> list[Any]:
        raise _RedisError("connection reset")


class _DownClient:
    """A live client whose every command fails as a lost connection would."""

    async def get(self, key: str) -> str | None:
        raise _RedisError("connection reset")

    def pipeline(self, transaction: bool = False) -> _DownPipeline:
        return _DownPipeline()

    async def ping(self) -> bool:
        raise _RedisError("connection refused")


class _UpClient:
    async def ping(self) -> bool:
        return True


def _live(gk_redis: Any, client: Any) -> Any:
    store = gk_redis.ResilientRedis("redis://unused")
    store._using_redis = True
    store._redis_client = client
    store._schedule_reconnect = lambda: None
    return store


def test_a_failed_connection_at_startup_counts_one_fallback(
    gk_redis: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(gk_redis, "_open_client", lambda *a, **k: _DownClient())
    store = gk_redis.ResilientRedis("redis://unused")
    store._schedule_reconnect = lambda: None
    asyncio.run(store.connect())
    assert store.backend_name == "memory"
    assert _counts(gk_redis) == (1, 0)


def test_the_rate_limiters_pipeline_counts_one_fallback_and_still_counts_in_memory(
    gk_redis: Any,
) -> None:
    store = _live(gk_redis, _DownClient())

    async def limit() -> list[Any]:
        async with store.pipeline(transaction=True) as pipe:
            pipe.incr("ratelimit:t-1:600")
            pipe.expire("ratelimit:t-1:600", 120)
            return await pipe.execute()

    assert asyncio.run(limit())[0] == 1
    assert store.backend_name == "memory"
    assert _counts(gk_redis) == (1, 0)
    # Already in memory: the next request is served there and not counted again.
    assert asyncio.run(limit())[0] == 2
    assert _counts(gk_redis) == (1, 0)


def test_an_operation_failure_counts_one_fallback_per_switch(gk_redis: Any) -> None:
    store = _live(gk_redis, _DownClient())

    async def run() -> None:
        assert await store.get("gk:session:x") is None
        assert await store.get("gk:session:x") is None

    asyncio.run(run())
    assert _counts(gk_redis) == (1, 0)
    # Back on Redis, a second outage counts again.
    store._using_redis = True
    asyncio.run(store.get("gk:session:x"))
    assert _counts(gk_redis) == (2, 0)


def test_a_recovery_counts_one_reconnection(gk_redis: Any) -> None:
    store = gk_redis.ResilientRedis("redis://unused", base_delay=0.0)
    store._redis_client = _UpClient()
    asyncio.run(store._reconnect_loop())
    assert store.backend_name == "redis"
    assert _counts(gk_redis) == (0, 1)
