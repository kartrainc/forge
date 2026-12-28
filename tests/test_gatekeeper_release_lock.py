"""The own-organization lock is released only by the sign-in that holds it.

``_release_lock`` used to call ``pipe.watch()`` on a ``ResilientPipeline``,
which has no ``watch``: the first ``/callback`` of a new person raised
``AttributeError`` after the organization was created, and the lock stayed
until its TTL. The release is now one atomic compare-and-delete
(``delete_if_equals``): a WATCH/MULTI transaction on the live Redis client,
the in-memory equivalent on fallback.

Loads the shipped gatekeeper template modules in isolation with heavy deps
stubbed, like tests/test_gatekeeper_internal_token_cache.py.
"""

from __future__ import annotations

import ast
import asyncio
import importlib.util
import logging
import sys
import types
from pathlib import Path
from typing import Any

import pytest

_GK = (
    Path(__file__).resolve().parent.parent
    / "forge"
    / "features"
    / "auth"
    / "templates"
    / "platform_auth_gatekeeper"
    / "all"
    / "files"
    / "deploy"
    / "infra"
    / "gatekeeper"
    / "src"
    / "app"
    / "gatekeeper"
)


class _RedisError(Exception):
    pass


class _RedisTimeout(_RedisError):
    pass


class _StubPool:
    """Stands in for redis-py's BlockingConnectionPool: ``error`` is what
    acquiring a connection raises."""

    error: BaseException | None = None

    async def get_connection(self, *args: Any, **kwargs: Any) -> object:
        if self.error is not None:
            raise self.error
        return object()


class _StubRetry:
    """Stands in for redis-py's asyncio ``Retry``: records how it was built."""

    def __init__(self, backoff: Any, retries: int, supported_errors: tuple[type, ...] = ()) -> None:
        self.backoff, self.retries, self.supported_errors = backoff, retries, supported_errors


class _StubNoBackoff:
    pass


class _WatchError(Exception):
    pass


class _Counter:
    """Stands in for a prometheus_client counter."""

    def __init__(self) -> None:
        self.value = 0

    def inc(self) -> None:
        self.value += 1


def _load_redis_module() -> types.ModuleType:
    stubs = {
        "redis": types.ModuleType("redis"),
        "redis.asyncio": types.ModuleType("redis.asyncio"),
        "redis.asyncio.retry": types.ModuleType("redis.asyncio.retry"),
        "redis.backoff": types.ModuleType("redis.backoff"),
        "app": types.ModuleType("app"),
        "app.gatekeeper": types.ModuleType("app.gatekeeper"),
        "app.middleware": types.ModuleType("app.middleware"),
        "app.gatekeeper.config": types.ModuleType("app.gatekeeper.config"),
        "app.gatekeeper.metrics": types.ModuleType("app.gatekeeper.metrics"),
        "app.middleware.log_redaction": types.ModuleType("app.middleware.log_redaction"),
    }
    stubs["app.gatekeeper.metrics"].REDIS_FALLBACK_EVENTS = _Counter()  # type: ignore[attr-defined]
    stubs["app.gatekeeper.metrics"].REDIS_RECONNECTIONS = _Counter()  # type: ignore[attr-defined]
    aio = stubs["redis.asyncio"]
    aio.Redis = object  # type: ignore[attr-defined]
    aio.ConnectionError = _RedisError  # type: ignore[attr-defined]
    aio.TimeoutError = _RedisTimeout  # type: ignore[attr-defined]
    aio.BlockingConnectionPool = _StubPool  # type: ignore[attr-defined]
    aio.WatchError = _WatchError  # type: ignore[attr-defined]
    stubs["redis"].asyncio = aio  # type: ignore[attr-defined]
    stubs["redis.asyncio.retry"].Retry = _StubRetry  # type: ignore[attr-defined]
    stubs["redis.backoff"].NoBackoff = _StubNoBackoff  # type: ignore[attr-defined]
    stubs["app.gatekeeper.config"].get_settings = lambda: types.SimpleNamespace()  # type: ignore[attr-defined]
    stubs["app.middleware.log_redaction"].redact_url = lambda url: url  # type: ignore[attr-defined]
    saved = {name: sys.modules.get(name) for name in stubs}
    sys.modules.update(stubs)
    try:
        spec = importlib.util.spec_from_file_location("gk_redis_under_test", _GK / "redis.py")
        assert spec and spec.loader
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
    finally:
        for name, previous in saved.items():
            if previous is None:
                sys.modules.pop(name, None)
            else:
                sys.modules[name] = previous
    return module


def _shipped_release_lock() -> Any:
    """The ``_release_lock`` of routes.py, taken from the shipped source."""
    tree = ast.parse((_GK / "routes.py").read_text(encoding="utf-8"))
    node = next(
        n for n in tree.body if isinstance(n, ast.AsyncFunctionDef) and n.name == "_release_lock"
    )
    namespace: dict[str, Any] = {"Any": Any, "logger": logging.getLogger("release-lock-test")}
    exec(compile(ast.Module([node], []), "routes.py", "exec"), namespace)  # noqa: S102
    return namespace["_release_lock"]


@pytest.fixture(scope="module")
def gk_redis() -> types.ModuleType:
    return _load_redis_module()


def _resilient(gk_redis: types.ModuleType) -> Any:
    client = gk_redis.ResilientRedis("redis://unused")
    assert client.backend_name == "memory"
    return client


def test_in_memory_delete_if_equals_deletes_only_a_matching_value(gk_redis: Any) -> None:
    async def run() -> None:
        store = gk_redis.InMemoryStore()
        await store.set("lock", "mine", ex=60)
        assert await store.delete_if_equals("lock", "other") == 0
        assert await store.get("lock") == "mine"
        assert await store.delete_if_equals("lock", "mine") == 1
        assert await store.get("lock") is None
        assert await store.delete_if_equals("lock", "mine") == 0

    asyncio.run(run())


def test_in_memory_delete_if_equals_ignores_an_expired_key(gk_redis: Any) -> None:
    async def run() -> None:
        store = gk_redis.InMemoryStore()
        await store.set("lock", "mine", ex=60)
        store._expiry["lock"] = 0.0
        assert await store.delete_if_equals("lock", "mine") == 0

    asyncio.run(run())


def test_release_lock_frees_the_lock_of_its_own_sign_in(gk_redis: Any) -> None:
    """Regression: the release raised AttributeError and left the lock held."""

    async def run() -> None:
        redis = _resilient(gk_redis)
        assert await redis.set("lock", "token-a", nx=True, ex=60)
        await _shipped_release_lock()(redis, "lock", "token-a")
        assert await redis.get("lock") is None

    asyncio.run(run())


def test_release_lock_leaves_the_lock_of_a_later_sign_in(gk_redis: Any) -> None:
    """A holder that outlived the TTL must not remove the next sign-in's lock."""

    async def run() -> None:
        redis = _resilient(gk_redis)
        assert await redis.set("lock", "token-b", nx=True, ex=60)
        await _shipped_release_lock()(redis, "lock", "token-a")
        assert await redis.get("lock") == "token-b"

    asyncio.run(run())


class _LivePipeline:
    """A Redis pipeline double: WATCH, GET, then MULTI/DELETE/EXECUTE."""

    def __init__(self, client: _LiveClient) -> None:
        self._client = client
        self.queued: list[str] = []

    async def __aenter__(self) -> _LivePipeline:
        return self

    async def __aexit__(self, *exc: object) -> None:
        return None

    async def watch(self, key: str) -> None:
        self._client.events.append(("watch", key))
        if self._client.error is not None:
            raise self._client.error

    async def get(self, key: str) -> str | None:
        return self._client.data.get(key)

    def multi(self) -> None:
        self._client.events.append(("multi",))

    def delete(self, key: str) -> None:
        self.queued.append(key)

    async def execute(self) -> list[int]:
        if self._client.changed_meanwhile:
            raise _WatchError
        for key in self.queued:
            self._client.data.pop(key, None)
        return [len(self.queued)]


class _LiveClient:
    """A Redis client double whose pipeline records the transaction."""

    def __init__(self, data: dict[str, str] | None = None, error: Exception | None = None) -> None:
        self.data = data or {}
        self.error = error
        self.changed_meanwhile = False
        self.events: list[tuple[str, ...]] = []

    def pipeline(self, transaction: bool = False) -> _LivePipeline:
        assert transaction is True
        return _LivePipeline(self)


def _live(gk_redis: Any, client: _LiveClient) -> Any:
    redis = _resilient(gk_redis)
    redis._using_redis = True
    redis._redis_client = client
    redis._schedule_reconnect = lambda: None
    return redis


def test_delete_if_equals_is_one_watched_transaction_on_live_redis(gk_redis: Any) -> None:
    async def run() -> None:
        client = _LiveClient({"lock": "mine"})
        redis = _live(gk_redis, client)
        assert await redis.delete_if_equals("lock", "other") == 0
        assert client.data == {"lock": "mine"}
        assert await redis.delete_if_equals("lock", "mine") == 1
        assert client.data == {}
        assert ("multi",) in client.events

    asyncio.run(run())


def test_delete_if_equals_deletes_nothing_when_the_key_changed_meanwhile(gk_redis: Any) -> None:
    async def run() -> None:
        client = _LiveClient({"lock": "mine"})
        client.changed_meanwhile = True
        redis = _live(gk_redis, client)
        assert await redis.delete_if_equals("lock", "mine") == 0
        assert client.data == {"lock": "mine"}

    asyncio.run(run())


def test_delete_if_equals_falls_back_to_memory_when_redis_fails(gk_redis: Any) -> None:
    async def run() -> None:
        client = _LiveClient(error=_RedisError("down"))
        redis = _live(gk_redis, client)
        await redis._memory.set("lock", "mine", ex=60)
        assert await redis.delete_if_equals("lock", "mine") == 1
        assert await redis._memory.get("lock") is None
        assert redis._using_redis is False

    asyncio.run(run())


def test_release_lock_never_raises_when_redis_fails(gk_redis: Any, caplog: Any) -> None:
    """A release error must not turn a created organization into a 500."""

    class _Broken:
        async def delete_if_equals(self, key: str, value: str) -> int:
            raise RuntimeError("redis is unhappy")

    async def run() -> None:
        await _shipped_release_lock()(_Broken(), "lock", "token-a")

    with caplog.at_level(logging.WARNING, logger="release-lock-test"):
        asyncio.run(run())
    assert "Could not release the own-organization lock" in caplog.text


def test_the_gatekeeper_no_longer_watches_through_a_resilient_pipeline() -> None:
    routes = (_GK / "routes.py").read_text(encoding="utf-8")
    assert ".watch(" not in routes
    assert "WatchError" not in routes
