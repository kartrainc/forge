"""State another replica must read never goes to the gatekeeper's memory.

A deployed gatekeeper with two replicas showed two faults after its Redis pod
was rescheduled:

- The pool's connections, which the server had closed, were reused: the first
  command on one failed as a lost connection, and the whole process switched
  to its in-memory store. Nothing checked a connection before handing it
  out.
- In memory, ``/auth/login`` stored a sign-in's state where only that replica
  could read it; the ``/callback`` that reached the other replica found none
  and answered 400. Sessions, grants and API keys fared the same way.

A connection the server closed, or one idle for more than a second that fails
a ``PING``, is now replaced before use, without sending any command twice, and
the shared view (``ResilientRedis.shared``) raises ``RedisUnavailable`` (503) while
Redis is down instead of reading or writing memory. Rate-limit counters and
caches keep the fallback.

Loads the shipped ``redis.py`` in isolation, like
tests/test_gatekeeper_overload.py; the generated handler and the stores'
wiring are exercised on a rendered gatekeeper by
``tests/runtime/gatekeeper_contract.py``.
"""

from __future__ import annotations

import ast
import asyncio
import types
from typing import Any

import pytest

from tests.test_gatekeeper_overload import _Client, _live
from tests.test_gatekeeper_release_lock import _GK, _load_redis_module, _RedisError, _RedisTimeout


@pytest.fixture
def gk_redis() -> types.ModuleType:
    return _load_redis_module()


def _down(gk_redis: Any) -> Any:
    store = gk_redis.ResilientRedis("redis://unused")
    store._schedule_reconnect = lambda: None
    assert store.backend_name == "memory"
    return store


def test_connections_are_pinged_when_idle_and_commands_never_retried(
    gk_redis: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    built: dict[str, Any] = {}

    def from_url(url: str, **options: Any) -> str:
        built.update(options)
        return "pool"

    monkeypatch.setattr(gk_redis._BoundedPool, "from_url", from_url, raising=False)
    monkeypatch.setattr(
        gk_redis.redis, "Redis", types.SimpleNamespace(from_pool=lambda pool: pool), raising=False
    )
    assert (
        gk_redis._open_client(
            "redis://cache:6379",
            max_connections=4,
            pool_timeout=0.5,
            socket_timeout=1.0,
            connect_timeout=0.5,
        )
        == "pool"
    )
    assert built["health_check_interval"] == 1
    assert "retry" not in built


class _Connection:
    def __init__(self, error: BaseException | None = None, *, closed: bool = False) -> None:
        self.error = error
        self.closed = closed
        self.calls: list[str] = []

    async def can_read(self) -> bool:
        return self.closed

    async def check_health(self) -> None:
        self.calls.append("ping")
        if self.error is not None:
            raise self.error

    async def disconnect(self) -> None:
        self.calls.append("disconnect")

    async def connect(self) -> None:
        self.calls.append("connect")


@pytest.mark.parametrize("error", [_RedisError("closed by server"), _RedisTimeout(), OSError()])
def test_a_connection_that_fails_its_ping_is_replaced_before_use(
    gk_redis: Any, error: BaseException
) -> None:
    connection = _Connection(error)
    asyncio.run(gk_redis._BoundedPool().ensure_connection(connection))
    assert connection.calls == ["ping", "disconnect", "connect"]


def test_a_connection_the_server_closed_is_replaced_without_a_ping(gk_redis: Any) -> None:
    connection = _Connection(closed=True)
    asyncio.run(gk_redis._BoundedPool().ensure_connection(connection))
    assert connection.calls == ["disconnect", "connect"]


def test_a_live_connection_is_handed_out_as_it_is(gk_redis: Any) -> None:
    connection = _Connection()
    asyncio.run(gk_redis._BoundedPool().ensure_connection(connection))
    assert connection.calls == ["ping"]


def test_redis_down_after_a_failed_ping_is_a_lost_connection(gk_redis: Any) -> None:
    class _Unreachable(_Connection):
        async def connect(self) -> None:
            raise _RedisError("connection refused")

    with pytest.raises(_RedisError):
        asyncio.run(gk_redis._BoundedPool().ensure_connection(_Unreachable(_RedisError())))


def test_shared_state_waits_at_most_five_seconds_for_the_reconnect_loop(gk_redis: Any) -> None:
    assert gk_redis.ResilientRedis("redis://unused")._max_delay == 5.0


@pytest.mark.parametrize(
    ("op", "args"),
    [
        ("get", ("gk:session:x",)),
        ("getdel", ("oidc:state:x",)),
        ("set", ("gk:own-organization:r:s", "token")),
        ("setex", ("oidc:state:x", 60, "envelope")),
        ("mget", ("gk:session:x", "gk:session:x:active")),
        ("ttl", ("gk:session:x",)),
        ("delete", ("gk:session:x",)),
        ("delete_if_equals", ("gk:own-organization:r:s", "token")),
        ("sadd", ("apikeys:t", "k")),
        ("smembers", ("apikeys:t",)),
        ("srem", ("apikeys:t", "k")),
    ],
)
def test_shared_state_is_refused_while_redis_is_down_and_never_written_to_memory(
    gk_redis: Any, op: str, args: tuple[Any, ...]
) -> None:
    store = _down(gk_redis)
    with pytest.raises(gk_redis.RedisUnavailable):
        asyncio.run(getattr(store.shared, op)(*args))
    assert store._memory._data == {}
    assert store._memory._sets == {}


def test_a_lost_connection_refuses_shared_state_and_switches_the_rest_once(
    gk_redis: Any,
) -> None:
    store = _live(gk_redis, _Client(_RedisError("connection reset")))
    with pytest.raises(gk_redis.RedisUnavailable):
        asyncio.run(store.shared.get("gk:session:x"))
    assert store.backend_name == "memory"
    assert gk_redis.REDIS_FALLBACK_EVENTS.value == 1
    # The rate limiter and the caches still use memory, with no second count.
    assert asyncio.run(store.get("ratelimit:t-1:600")) is None
    with pytest.raises(gk_redis.RedisUnavailable):
        asyncio.run(store.shared.get("gk:session:x"))
    assert gk_redis.REDIS_FALLBACK_EVENTS.value == 1


def test_a_busy_redis_is_busy_for_shared_state_too(gk_redis: Any) -> None:
    store = _live(gk_redis, _Client(_RedisTimeout("Timeout reading from socket")))
    store._answered()
    with pytest.raises(gk_redis.RedisBusy):
        asyncio.run(store.shared.get("gk:session:x"))
    assert store.backend_name == "redis"


def test_shared_reads_answer_from_redis_while_it_is_up(gk_redis: Any) -> None:
    store = _live(gk_redis, _Client())
    assert asyncio.run(store.shared.get("gk:session:x")) == "value"


def test_a_shared_pipeline_is_refused_while_redis_is_down(gk_redis: Any) -> None:
    store = _down(gk_redis)

    async def write() -> list[Any]:
        async with store.shared.pipeline(transaction=False) as pipe:
            pipe.setex("gk:session:x", 60, "body")
            return await pipe.execute()

    with pytest.raises(gk_redis.RedisUnavailable):
        asyncio.run(write())
    assert store._memory._data == {}


def test_a_shared_pipeline_that_loses_redis_is_not_replayed_in_memory(gk_redis: Any) -> None:
    store = _live(gk_redis, _Client(_RedisError("connection reset")))

    async def write() -> list[Any]:
        async with store.shared.pipeline(transaction=False) as pipe:
            pipe.incr("gk:session:x")
            pipe.expire("gk:session:x", 60)
            return await pipe.execute()

    with pytest.raises(gk_redis.RedisUnavailable):
        asyncio.run(write())
    assert store._memory._data == {}
    assert store.backend_name == "memory"
    assert gk_redis.REDIS_FALLBACK_EVENTS.value == 1


def _uses_shared(path: str, function: str) -> bool:
    """Whether *function* in *path* takes its client as ``get_redis().shared``."""
    tree = ast.parse((_GK / path).read_text(encoding="utf-8"))
    node = next(
        n
        for n in ast.walk(tree)
        if isinstance(n, ast.AsyncFunctionDef | ast.FunctionDef) and n.name == function
    )
    calls = [
        n
        for n in ast.walk(node)
        if isinstance(n, ast.Call) and getattr(n.func, "id", None) == "get_redis"
    ]
    shared = [
        n
        for n in ast.walk(node)
        if isinstance(n, ast.Attribute)
        and n.attr == "shared"
        and isinstance(n.value, ast.Call)
        and getattr(n.value.func, "id", None) == "get_redis"
    ]
    return bool(calls) and len(calls) == len(shared)


@pytest.mark.parametrize(
    ("path", "function"),
    [
        ("routes.py", "_store_auth_state"),
        ("routes.py", "_pop_auth_state"),
        ("routes.py", "_own_organization"),
        ("apikeys.py", "store_api_key"),
        ("apikeys.py", "validate_api_key"),
        ("tenant_config.py", "resolve_tenant_config"),
    ],
)
def test_shared_state_takes_the_shared_view(path: str, function: str) -> None:
    assert _uses_shared(path, function)


def test_every_api_key_operation_takes_the_shared_view() -> None:
    source = (_GK / "apikeys.py").read_text(encoding="utf-8")
    assert source.count("get_redis()") == source.count("get_redis().shared") == 4


def test_the_session_and_grant_stores_get_the_shared_view() -> None:
    source = (_GK.parent / "core" / "lifecycle.py").read_text(encoding="utf-8")
    assert "ServerSessionStore(\n            redis=client.shared," in source
    assert "DelegationGrantStore(\n                    redis=client.shared," in source
    assert "InternalTokenCache(\n            redis=client," in source


class _PingsAfter:
    """A client whose first pings raise ``error``, then answer."""

    def __init__(self, error: BaseException, failures: int = 1) -> None:
        self.error, self.failures, self.pings = error, failures, 0

    async def ping(self) -> bool:
        self.pings += 1
        if self.pings <= self.failures:
            raise self.error
        return True


def test_the_reconnect_loop_outlives_a_long_outage(gk_redis: Any) -> None:
    """2 ** 1024 overflows a float: the loop died after ~85 min at a 5 s cap,
    and shared state then answered 503 until the process restarted."""
    store = gk_redis.ResilientRedis("redis://unused", base_delay=0.0)
    store._attempt = 1030
    store._redis_client = client = _PingsAfter(_RedisError("connection refused"))
    asyncio.run(store._reconnect_loop())
    assert client.pings == 2
    assert store.backend_name == "redis"


def test_an_unexpected_reconnect_error_is_a_failed_attempt(gk_redis: Any) -> None:
    class _ResponseError(Exception):
        """redis-py's MISCONF answer to PING is a ResponseError, not a
        ConnectionError."""

    store = gk_redis.ResilientRedis("redis://unused", base_delay=0.0)
    store._redis_client = client = _PingsAfter(_ResponseError("MISCONF"))
    asyncio.run(store._reconnect_loop())
    assert client.pings == 2
    assert store.backend_name == "redis"
