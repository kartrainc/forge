"""An overloaded gatekeeper refuses at once instead of collapsing.

Measured on a deployed gatekeeper (one uvicorn process, 500m CPU): past its
capacity it accepted every request, opened a Redis connection for each one
waiting (about 650 per process, still open afterwards), and finished requests
Traefik's ForwardAuth had already answered with a 500 after 30 seconds. A
process that serves about 70 requests a second served 20.

- ``AdmissionMiddleware`` admits ``max_in_flight`` requests at once, a
  ForwardAuth check within a time budget; the rest get 503 with
  ``Retry-After``. Probes are always admitted.
- The Redis pool is bounded and operations time out, and overload is not an
  outage: a full pool, or a timeout while Redis still answers, raises
  ``RedisBusy`` (503) and keeps the live store; only a lost connection, or
  timeouts that go on for ``outage_after`` seconds with no answer, switch every
  session to the in-memory store.

Loads the shipped modules in isolation, like tests/test_gatekeeper_redis_fallback.py;
the generated handler and the middleware's place in the application are
exercised on a rendered gatekeeper by ``tests/runtime/gatekeeper_contract.py``.
"""

from __future__ import annotations

import asyncio
import importlib.util
import sys
import time
import types
from typing import Any

import pytest

from tests.test_gatekeeper_release_lock import _GK, _load_redis_module, _RedisError, _RedisTimeout

_ADMISSION = _GK.parent / "middleware" / "admission.py"


# ── Redis: overload is not an outage ────────────────────────────────────────


@pytest.fixture
def gk_redis() -> types.ModuleType:
    return _load_redis_module()


def _fallbacks(gk_redis: Any) -> int:
    return gk_redis.REDIS_FALLBACK_EVENTS.value


class _Client:
    """A live client whose commands raise ``error`` (or answer when None)."""

    def __init__(self, error: BaseException | None = None) -> None:
        self.error = error

    async def get(self, key: str) -> str | None:
        if self.error is not None:
            raise self.error
        return "value"

    def pipeline(self, transaction: bool = False) -> _Pipeline:
        return _Pipeline(self)


class _Pipeline:
    def __init__(self, client: _Client) -> None:
        self.client = client

    async def __aenter__(self) -> _Pipeline:
        return self

    async def __aexit__(self, *exc: object) -> None:
        return None

    def incr(self, key: str) -> None:
        pass

    def expire(self, key: str, seconds: int) -> None:
        pass

    async def execute(self) -> list[Any]:
        if self.client.error is not None:
            raise self.client.error
        return [1, True]


def _live(gk_redis: Any, client: _Client, **options: Any) -> Any:
    store = gk_redis.ResilientRedis("redis://unused", **options)
    store._using_redis = True
    store._redis_client = client
    store._schedule_reconnect = lambda: None
    return store


def test_a_full_pool_is_busy_not_an_outage(gk_redis: Any) -> None:
    pool = gk_redis._BoundedPool()
    exhausted = _RedisError("No connection available.")
    exhausted.__cause__ = TimeoutError()
    pool.error = exhausted
    with pytest.raises(gk_redis.RedisBusy):
        asyncio.run(pool.get_connection())


def test_a_refused_connection_from_the_pool_stays_a_connection_error(gk_redis: Any) -> None:
    pool = gk_redis._BoundedPool()
    pool.error = _RedisError("Connection refused")
    with pytest.raises(_RedisError):
        asyncio.run(pool.get_connection())


def test_busy_propagates_and_keeps_the_live_store(gk_redis: Any) -> None:
    store = _live(gk_redis, _Client(gk_redis.RedisBusy("no free Redis connection")))
    with pytest.raises(gk_redis.RedisBusy):
        asyncio.run(store.get("gk:session:x"))
    assert store.backend_name == "redis"
    assert _fallbacks(gk_redis) == 0


def test_the_first_timeout_is_busy_however_long_redis_was_quiet(gk_redis: Any) -> None:
    store = _live(gk_redis, _Client(_RedisTimeout("Timeout reading from socket")), outage_after=5.0)
    store._answered()
    with pytest.raises(gk_redis.RedisBusy):
        asyncio.run(store.get("gk:session:x"))
    assert store.backend_name == "redis"
    assert _fallbacks(gk_redis) == 0


def test_timeouts_that_go_on_for_outage_after_switch_to_memory(gk_redis: Any) -> None:
    store = _live(gk_redis, _Client(_RedisTimeout("Timeout reading from socket")), outage_after=5.0)
    with pytest.raises(gk_redis.RedisBusy):
        asyncio.run(store.get("gk:session:x"))
    store._timing_out_since -= 6.0
    assert asyncio.run(store.get("gk:session:x")) is None
    assert store.backend_name == "memory"
    assert _fallbacks(gk_redis) == 1


def test_a_timeout_after_a_quiet_gap_starts_the_count_again(gk_redis: Any) -> None:
    store = _live(gk_redis, _Client(_RedisTimeout("Timeout reading from socket")), outage_after=5.0)
    with pytest.raises(gk_redis.RedisBusy):
        asyncio.run(store.get("gk:session:x"))
    store._timing_out_since -= 60.0
    store._last_timeout -= 60.0
    with pytest.raises(gk_redis.RedisBusy):
        asyncio.run(store.get("gk:session:x"))
    assert store.backend_name == "redis"
    assert _fallbacks(gk_redis) == 0


def test_an_answer_restarts_the_outage_clock(gk_redis: Any) -> None:
    client = _Client()
    store = _live(gk_redis, client, outage_after=5.0)
    store._timing_out_since = time.monotonic() - 6.0
    assert asyncio.run(store.get("k")) == "value"
    client.error = _RedisTimeout("Timeout reading from socket")
    with pytest.raises(gk_redis.RedisBusy):
        asyncio.run(store.get("k"))
    assert _fallbacks(gk_redis) == 0


def test_a_busy_reconnect_ping_is_a_failed_attempt_not_the_end_of_the_loop(gk_redis: Any) -> None:
    class _BusyThenUp:
        pings = 0

        async def ping(self) -> bool:
            self.pings += 1
            if self.pings == 1:
                raise gk_redis.RedisBusy("no free Redis connection")
            return True

    store = gk_redis.ResilientRedis("redis://unused", base_delay=0.0)
    store._redis_client = client = _BusyThenUp()
    asyncio.run(store._reconnect_loop())
    assert client.pings == 2
    assert store.backend_name == "redis"


def test_a_lost_connection_still_switches_to_memory(gk_redis: Any) -> None:
    store = _live(gk_redis, _Client(_RedisError("connection reset")))
    assert asyncio.run(store.get("gk:session:x")) is None
    assert store.backend_name == "memory"
    assert _fallbacks(gk_redis) == 1


def test_a_busy_pipeline_is_refused_not_replayed_in_memory(gk_redis: Any) -> None:
    store = _live(gk_redis, _Client(_RedisTimeout("Timeout reading from socket")))
    store._answered()

    async def limit() -> list[Any]:
        async with store.pipeline(transaction=True) as pipe:
            pipe.incr("ratelimit:t-1:600")
            pipe.expire("ratelimit:t-1:600", 120)
            return await pipe.execute()

    with pytest.raises(gk_redis.RedisBusy):
        asyncio.run(limit())
    assert store.backend_name == "redis"
    assert asyncio.run(store._memory.get("ratelimit:t-1:600")) is None


def test_the_pool_takes_its_size_and_timeouts_from_the_settings(
    gk_redis: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    opened: dict[str, Any] = {}

    class _Up:
        async def ping(self) -> bool:
            return True

    def open_client(url: str, **options: Any) -> _Up:
        opened.update(options, url=url)
        return _Up()

    settings = types.SimpleNamespace(
        redis_url="redis://cache:6379",
        gatekeeper_max_in_flight=20,
        redis_pool_timeout_seconds=0.25,
        redis_socket_timeout_seconds=0.75,
        redis_connect_timeout_seconds=0.3,
        redis_outage_after_seconds=4.0,
    )
    monkeypatch.setattr(gk_redis, "get_settings", lambda: settings)
    monkeypatch.setattr(gk_redis, "_open_client", open_client)
    monkeypatch.setattr(gk_redis, "_client", None)
    client = asyncio.run(gk_redis.init_redis())
    assert opened == {
        "url": "redis://cache:6379",
        "max_connections": 44,
        "pool_timeout": 0.25,
        "socket_timeout": 0.75,
        "connect_timeout": 0.3,
    }
    assert client._outage_after == 4.0
    assert client.backend_name == "redis"


# ── Admission ───────────────────────────────────────────────────────────────


class _Refusals:
    def __init__(self) -> None:
        self.counts: dict[str, int] = {}

    def labels(self, *, reason: str) -> _Refusals:
        self._reason = reason
        return self

    def inc(self) -> None:
        self.counts[self._reason] = self.counts.get(self._reason, 0) + 1


def _load_admission() -> tuple[types.ModuleType, _Refusals]:
    refusals = _Refusals()
    stubs = {
        "app": types.ModuleType("app"),
        "app.gatekeeper": types.ModuleType("app.gatekeeper"),
        "app.gatekeeper.metrics": types.ModuleType("app.gatekeeper.metrics"),
        "starlette": types.ModuleType("starlette"),
        "starlette.types": types.ModuleType("starlette.types"),
    }
    stubs["app.gatekeeper.metrics"].OVERLOAD_REFUSALS = refusals  # type: ignore[attr-defined]
    for name in ("ASGIApp", "Message", "Receive", "Scope", "Send"):
        setattr(stubs["starlette.types"], name, Any)
    saved = {name: sys.modules.get(name) for name in stubs}
    sys.modules.update(stubs)
    try:
        spec = importlib.util.spec_from_file_location("gk_admission_under_test", _ADMISSION)
        assert spec and spec.loader
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
    finally:
        for name, previous in saved.items():
            if previous is None:
                sys.modules.pop(name, None)
            else:
                sys.modules[name] = previous
    return module, refusals


class _App:
    """An ASGI app that answers 200, optionally after waiting on ``gate``."""

    def __init__(self, *, gate: asyncio.Event | None = None, delay: float = 0.0,
                 start_first: bool = False, error: BaseException | None = None) -> None:
        self.gate, self.delay, self.start_first, self.error = gate, delay, start_first, error
        self.calls = 0

    async def __call__(self, scope: dict, receive: Any, send: Any) -> None:
        self.calls += 1
        if self.start_first:
            await send({"type": "http.response.start", "status": 200, "headers": []})
        if self.gate is not None:
            await self.gate.wait()
        if self.delay:
            await asyncio.sleep(self.delay)
        if self.error is not None:
            raise self.error
        if not self.start_first:
            await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b"ok"})


async def _call(middleware: Any, path: str = "/auth", scope_type: str = "http") -> list[dict]:
    sent: list[dict] = []

    async def receive() -> dict:
        return {"type": "http.request", "body": b"", "more_body": False}

    async def send(message: dict) -> None:
        sent.append(message)

    await middleware({"type": scope_type, "path": path}, receive, send)
    return sent


def _status(sent: list[dict]) -> list[int]:
    return [m["status"] for m in sent if m["type"] == "http.response.start"]


def _headers(sent: list[dict]) -> dict[bytes, bytes]:
    return dict(next(m for m in sent if m["type"] == "http.response.start")["headers"])


@pytest.fixture
def admission() -> tuple[types.ModuleType, _Refusals]:
    return _load_admission()


def test_requests_within_the_limit_pass_and_release_their_slot(admission: Any) -> None:
    module, refusals = admission
    middleware = module.AdmissionMiddleware(_App(), max_in_flight=2, budget_seconds=1.0)
    assert _status(asyncio.run(_call(middleware))) == [200]
    assert middleware.in_flight == 0
    assert refusals.counts == {}


def test_past_the_limit_the_answer_is_503_at_once_and_the_app_is_not_called(
    admission: Any,
) -> None:
    module, refusals = admission

    async def run() -> tuple[list[dict], list[dict], _App]:
        gate = asyncio.Event()
        app = _App(gate=gate)
        middleware = module.AdmissionMiddleware(app, max_in_flight=1, budget_seconds=5.0)
        first = asyncio.create_task(_call(middleware))
        await asyncio.sleep(0)
        refused = await _call(middleware)
        gate.set()
        return await first, refused, app

    admitted, refused, app = asyncio.run(run())
    assert _status(admitted) == [200]
    assert _status(refused) == [503]
    assert _headers(refused)[b"retry-after"] == b"1"
    assert refused[-1]["body"] == b'{"code": "overloaded"}'
    assert app.calls == 1
    assert refusals.counts == {"in_flight": 1}


@pytest.mark.parametrize("path", ["/api/v1/live", "/api/v1/ready", "/metrics", "/auth/jwks"])
def test_probes_are_admitted_when_the_process_is_full(admission: Any, path: str) -> None:
    module, refusals = admission
    middleware = module.AdmissionMiddleware(_App(), max_in_flight=1, budget_seconds=1.0)
    middleware.in_flight = middleware.other_in_flight = 1
    assert _status(asyncio.run(_call(middleware, path))) == [200]
    assert refusals.counts == {}


def test_lifespan_passes_through(admission: Any) -> None:
    module, _ = admission
    seen: list[str] = []

    async def app(scope: dict, receive: Any, send: Any) -> None:
        seen.append(scope["type"])

    middleware = module.AdmissionMiddleware(app, max_in_flight=1, budget_seconds=1.0)
    middleware.in_flight = 1
    asyncio.run(_call(middleware, scope_type="lifespan"))
    assert seen == ["lifespan"]


def test_past_the_budget_the_work_stops_and_the_answer_is_503(admission: Any) -> None:
    module, refusals = admission
    middleware = module.AdmissionMiddleware(_App(delay=1.0), max_in_flight=2, budget_seconds=0.05)
    sent = asyncio.run(_call(middleware))
    assert _status(sent) == [503]
    assert middleware.in_flight == 0
    assert refusals.counts == {"budget": 1}


def test_past_the_budget_a_started_answer_gets_no_second_one(admission: Any) -> None:
    module, refusals = admission
    middleware = module.AdmissionMiddleware(
        _App(delay=1.0, start_first=True), max_in_flight=2, budget_seconds=0.05
    )
    sent = asyncio.run(_call(middleware))
    assert _status(sent) == [200]
    assert middleware.in_flight == 0
    assert refusals.counts == {"budget": 1}


def test_only_forward_auth_has_a_budget(admission: Any) -> None:
    module, refusals = admission
    middleware = module.AdmissionMiddleware(_App(delay=0.2), max_in_flight=2, budget_seconds=0.05)
    assert _status(asyncio.run(_call(middleware, "/callback"))) == [200]
    assert middleware.other_in_flight == 0
    assert refusals.counts == {}


def test_stalled_sign_ins_cannot_take_the_slots_of_forward_auth(admission: Any) -> None:
    module, refusals = admission

    async def run() -> tuple[list[dict], list[dict], list[dict]]:
        gate = asyncio.Event()
        middleware = module.AdmissionMiddleware(_App(gate=gate), max_in_flight=1, budget_seconds=5.0)
        stalled = asyncio.create_task(_call(middleware, "/callback"))
        await asyncio.sleep(0)
        another = await _call(middleware, "/callback")
        check = asyncio.create_task(_call(middleware, "/auth"))
        await asyncio.sleep(0)
        gate.set()
        return await stalled, another, await check

    stalled, another, check = asyncio.run(run())
    assert _status(stalled) == [200]
    assert _status(another) == [503]
    assert _status(check) == [200]
    assert refusals.counts == {"in_flight": 1}


def test_a_timeout_raised_by_the_app_is_not_the_budget(admission: Any) -> None:
    module, refusals = admission
    middleware = module.AdmissionMiddleware(
        _App(error=TimeoutError("upstream")), max_in_flight=1, budget_seconds=1.0
    )
    with pytest.raises(TimeoutError, match="upstream"):
        asyncio.run(_call(middleware))
    assert middleware.in_flight == 0
    assert refusals.counts == {}


def test_an_error_releases_the_slot_and_propagates(admission: Any) -> None:
    module, _ = admission
    middleware = module.AdmissionMiddleware(
        _App(error=RuntimeError("boom")), max_in_flight=1, budget_seconds=1.0
    )
    with pytest.raises(RuntimeError):
        asyncio.run(_call(middleware))
    assert middleware.in_flight == 0


def test_a_cancelled_request_releases_its_slot(admission: Any) -> None:
    module, _ = admission

    async def run() -> int:
        middleware = module.AdmissionMiddleware(
            _App(gate=asyncio.Event()), max_in_flight=1, budget_seconds=5.0
        )
        task = asyncio.create_task(_call(middleware))
        await asyncio.sleep(0)
        assert middleware.in_flight == 1
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        return middleware.in_flight

    assert asyncio.run(run()) == 0
