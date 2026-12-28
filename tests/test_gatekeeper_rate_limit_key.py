"""The gatekeeper's rate-limit key port (ADR-017), on the shipped template.

``ratelimit.py`` is loaded in isolation with FastAPI and the Redis accessor
stubbed, like tests/test_gatekeeper_release_lock.py; the call sites in
``routes.py`` and the exception handler are checked on the shipped source.
The behaviour at the HTTP level (``/auth``, the generated handlers, the four
call sites) is exercised on a rendered gatekeeper by
``tests/runtime/gatekeeper_contract.py``.
"""

from __future__ import annotations

import ast
import asyncio
import importlib.util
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
)


class _HTTPException(Exception):
    def __init__(
        self, status_code: int, detail: Any = None, headers: dict[str, str] | None = None
    ) -> None:
        super().__init__(status_code, detail)
        self.status_code, self.detail, self.headers = status_code, detail, headers


class _Redis:
    """Records every command the limiter sends."""

    def __init__(self, tiers: dict[str, str] | None = None) -> None:
        self.tiers = tiers or {}
        self.counts: dict[str, int] = {}
        self.calls: list[tuple[Any, ...]] = []

    async def get(self, key: str) -> str | None:
        self.calls.append(("get", key))
        return self.tiers.get(key)

    def pipeline(self, transaction: bool = False) -> _Pipeline:
        self.calls.append(("pipeline", transaction))
        return _Pipeline(self)


class _Pipeline:
    def __init__(self, redis: _Redis) -> None:
        self.redis, self.ops = redis, []

    async def __aenter__(self) -> _Pipeline:
        return self

    async def __aexit__(self, *exc: object) -> None:
        return None

    def incr(self, key: str) -> None:
        self.ops.append(("incr", key))

    def expire(self, key: str, seconds: int) -> None:
        self.ops.append(("expire", key, seconds))

    async def execute(self) -> list[Any]:
        results: list[Any] = []
        for op in self.ops:
            self.redis.calls.append(op)
            if op[0] == "incr":
                self.redis.counts[op[1]] = self.redis.counts.get(op[1], 0) + 1
                results.append(self.redis.counts[op[1]])
            else:
                results.append(True)
        return results


class _RedisBusy(Exception):
    pass


class _RedisUnavailable(Exception):
    pass


@pytest.fixture
def limiter() -> Any:
    holder = types.SimpleNamespace(redis=_Redis())
    stubs = {
        "fastapi": types.ModuleType("fastapi"),
        "app": types.ModuleType("app"),
        "app.gatekeeper": types.ModuleType("app.gatekeeper"),
        "app.gatekeeper.redis": types.ModuleType("app.gatekeeper.redis"),
    }
    stubs["fastapi"].HTTPException = _HTTPException  # type: ignore[attr-defined]
    stubs["app.gatekeeper.redis"].get_redis = lambda: holder.redis  # type: ignore[attr-defined]
    stubs["app.gatekeeper.redis"].RedisBusy = _RedisBusy  # type: ignore[attr-defined]
    stubs["app.gatekeeper.redis"].RedisUnavailable = _RedisUnavailable  # type: ignore[attr-defined]
    saved = {name: sys.modules.get(name) for name in stubs}
    sys.modules.update(stubs)
    try:
        spec = importlib.util.spec_from_file_location(
            "gk_ratelimit_under_test", _GK / "gatekeeper" / "ratelimit.py"
        )
        assert spec and spec.loader
        module = importlib.util.module_from_spec(spec)
        sys.modules[spec.name] = module  # dataclasses resolve the module by name
        spec.loader.exec_module(module)
    finally:
        for name, previous in saved.items():
            if previous is None:
                sys.modules.pop(name, None)
            else:
                sys.modules[name] = previous
    module.time = types.SimpleNamespace(time=lambda: 600 * 60 + 30)  # type: ignore[attr-defined]
    module.holder = holder  # type: ignore[attr-defined]
    yield module
    sys.modules.pop("gk_ratelimit_under_test", None)


def _subject(limiter: Any, **fields: Any) -> Any:
    values = {
        "tenant_id": "t-1",
        "auth_method": "jwt",
        "claims": {"iss": "https://issuer.test/realms/app", "sub": "alice"},
        "host": "app.localhost",
        "default_limit": 600,
        **fields,
    }
    return limiter.RateLimitSubject(**values)


async def _check(limiter: Any, subject: Any) -> dict[str, str]:
    """The composition ``routes._check_rate_limit`` performs, without its metrics."""
    key = await limiter.resolve_rate_limit_key(subject)
    if key.limit is None:
        quota = await limiter.get_tenant_quota(subject.tenant_id, subject.default_limit)
    else:
        quota = key.limit
    return await limiter.enforce_rate_limit(key.key, quota, name=key.name)


def test_the_default_sends_the_same_redis_commands_as_before(limiter: Any) -> None:
    """GET the tier, then INCR and EXPIRE 120 of ``ratelimit:<tenant>:<window>``."""
    limiter.holder.redis = _Redis({"tenant_tier:t-1": "2"})
    assert limiter.get_rate_limit_key() is limiter.tenant_key

    async def run() -> list[Any]:
        outcomes: list[Any] = []
        for _ in range(3):
            try:
                outcomes.append(await _check(limiter, _subject(limiter)))
            except _HTTPException as exc:
                outcomes.append(exc)
        return outcomes

    first, second, third = asyncio.run(run())
    one_request = [
        ("get", "tenant_tier:t-1"),
        ("pipeline", True),
        ("incr", "ratelimit:t-1:600"),
        ("expire", "ratelimit:t-1:600", 120),
    ]
    assert limiter.holder.redis.calls == one_request * 3
    assert first["X-RateLimit-Remaining"] == "1" and second["X-RateLimit-Remaining"] == "0"
    assert first["X-RateLimit-Limit"] == "2" and first["X-RateLimit-Reset"] == str(601 * 60)
    assert first["RateLimit-Policy"] == '"tenant";q=2;w=60'
    assert first["RateLimit"] == '"tenant";r=1;t=30'
    assert "Retry-After" not in second
    assert isinstance(third, _HTTPException) and third.status_code == 429
    assert third.detail == "Too Many Requests. Tenant quota exceeded."
    assert third.headers == {
        "X-RateLimit-Limit": "2",
        "X-RateLimit-Remaining": "0",
        "X-RateLimit-Reset": str(601 * 60),
        "RateLimit-Policy": '"tenant";q=2;w=60',
        "RateLimit": '"tenant";r=0;t=30',
        "Retry-After": "30",
    }


def test_a_registered_limit_skips_the_tier_and_keys_its_own_bucket(limiter: Any) -> None:
    limiter.set_rate_limit_key(
        lambda s: limiter.RateLimitKey(f"user:{s.claims['sub']}", limit=5, name="user")
    )
    headers = asyncio.run(_check(limiter, _subject(limiter)))
    assert limiter.holder.redis.calls == [
        ("pipeline", True),
        ("incr", "ratelimit:user:alice:600"),
        ("expire", "ratelimit:user:alice:600", 120),
    ]
    assert headers["RateLimit-Policy"] == '"user";q=5;w=60'


def test_sync_async_and_restoring_the_default(limiter: Any) -> None:
    async def per_user(subject: Any) -> Any:
        return limiter.RateLimitKey(f"user:{subject.claims['sub']}", name="user")

    limiter.set_rate_limit_key(per_user)
    assert asyncio.run(limiter.resolve_rate_limit_key(_subject(limiter))).key == "user:alice"
    limiter.set_rate_limit_key(limiter.tenant_key)
    assert asyncio.run(limiter.resolve_rate_limit_key(_subject(limiter))).key == "t-1"
    limiter.set_rate_limit_key(None)
    assert limiter.get_rate_limit_key() is limiter.tenant_key
    with pytest.raises(TypeError):
        limiter.set_rate_limit_key("tenant")


def test_an_identity_error_passes_through_with_its_name(limiter: Any) -> None:
    def refuse(subject: Any) -> Any:
        raise limiter.RateLimitIdentityError("no subject", name="user")

    limiter.set_rate_limit_key(refuse)
    with pytest.raises(limiter.RateLimitIdentityError) as caught:
        asyncio.run(limiter.resolve_rate_limit_key(_subject(limiter)))
    assert caught.value.name == "user"


def test_a_busy_redis_passes_through_as_overload_not_a_key_error(limiter: Any) -> None:
    def busy(subject: Any) -> Any:
        raise _RedisBusy("no free Redis connection")

    limiter.set_rate_limit_key(busy)
    with pytest.raises(_RedisBusy):
        asyncio.run(limiter.resolve_rate_limit_key(_subject(limiter)))


def test_redis_down_passes_through_as_unavailable_not_a_key_error(limiter: Any) -> None:
    def down(subject: Any) -> Any:
        raise _RedisUnavailable("Redis is down")

    limiter.set_rate_limit_key(down)
    with pytest.raises(_RedisUnavailable):
        asyncio.run(limiter.resolve_rate_limit_key(_subject(limiter)))


def _limit_bypassed(limiter: Any) -> Any:
    key = limiter.RateLimitKey("user:x", limit=1)
    object.__setattr__(key, "limit", -1)
    return key


def _missing_claim(limiter: Any, subject: Any) -> Any:
    raise KeyError("sub")


@pytest.mark.parametrize(
    "result",
    [
        _missing_claim,
        lambda limiter, s: None,
        lambda limiter, s: ("user:x", 5),
        lambda limiter, s: limiter.RateLimitKey("user:x", limit=0),
        lambda limiter, s: _limit_bypassed(limiter),
    ],
)
def test_any_other_failure_is_a_key_error_never_a_key(limiter: Any, result: Any) -> None:
    limiter.set_rate_limit_key(lambda s: result(limiter, s))
    with pytest.raises(limiter.RateLimitKeyError):
        asyncio.run(limiter.resolve_rate_limit_key(_subject(limiter)))


@pytest.mark.parametrize(
    "fields",
    [
        {"key": ""},
        {"limit": 0},
        {"limit": -5},
        {"limit": False},
        {"limit": 1.5},
        {"name": ""},
        {"name": "a b"},
        {"name": '"x"'},
        {"name": "n" * 65},
    ],
)
def test_an_invalid_key_is_refused_when_built(limiter: Any, fields: dict[str, Any]) -> None:
    with pytest.raises(ValueError):
        limiter.RateLimitKey(**{"key": "user:x", **fields})


def test_the_subject_is_a_read_only_copy(limiter: Any) -> None:
    claims = {"sub": "alice"}
    subject = _subject(limiter, claims=claims)
    claims["sub"] = "mallory"
    assert subject.claims["sub"] == "alice"
    with pytest.raises(TypeError):
        subject.claims["sub"] = "mallory"


def test_nested_claims_are_read_only_and_not_shared(limiter: Any) -> None:
    """The call sites mint the internal token from the same payload after the
    key function returns: nothing it does to the claims may reach it."""
    claims = {
        "sub": "alice",
        "realm_access": {"roles": ["user"]},
        "groups": ["/vendor-a"],
        "resource_access": {"console": {"roles": ["viewer"]}},
    }
    subject = _subject(limiter, claims=claims)
    with pytest.raises(AttributeError):
        subject.claims["realm_access"]["roles"].append("admin")
    with pytest.raises(TypeError):
        subject.claims["realm_access"]["roles"] = ["admin"]
    with pytest.raises(TypeError):
        subject.claims["resource_access"]["console"]["roles"] = ["admin"]
    with pytest.raises(AttributeError):
        subject.claims["groups"].append("/vendor-b")
    assert claims == {
        "sub": "alice",
        "realm_access": {"roles": ["user"]},
        "groups": ["/vendor-a"],
        "resource_access": {"console": {"roles": ["viewer"]}},
    }
    # Nothing is shared: a later change to the payload does not reach the subject.
    claims["realm_access"]["roles"].append("admin")
    assert list(subject.claims["realm_access"]["roles"]) == ["user"]
    assert "user" in subject.claims["realm_access"]["roles"]


def _calls(tree: ast.AST, name: str) -> list[ast.Call]:
    return [
        node
        for node in ast.walk(tree)
        if isinstance(node, ast.Call) and getattr(node.func, "id", None) == name
    ]


def test_every_call_site_passes_a_subject_of_verified_data() -> None:
    tree = ast.parse((_GK / "gatekeeper" / "routes.py").read_text(encoding="utf-8"))
    calls = _calls(tree, "_check_rate_limit")
    methods = []
    for call in calls:
        subject = call.args[0]
        assert isinstance(subject, ast.Call) and getattr(subject.func, "id", None) == (
            "RateLimitSubject"
        )
        fields = {kw.arg: kw.value for kw in subject.keywords}
        assert set(fields) == {"tenant_id", "auth_method", "claims", "host", "default_limit"}
        methods.append(ast.literal_eval(fields["auth_method"]))
        assert ast.unparse(fields["default_limit"]) == "tc.rate_limit"
        # The host /auth resolved its configuration from, the refresh path's too.
        assert ast.unparse(fields["host"]) == "hostname"
    assert sorted(methods) == ["api_key", "jwt", "jwt", "test_bypass"]
    # No call site enforces a limit of its own.
    assert len(_calls(tree, "enforce_rate_limit")) == 1


def test_the_http_exception_handler_keeps_the_exception_headers() -> None:
    tree = ast.parse((_GK / "core" / "errors.py").read_text(encoding="utf-8"))
    handler = next(
        node
        for node in tree.body
        if isinstance(node, ast.FunctionDef) and node.name == "http_exception_handler"
    )
    responses = [
        {kw.arg: ast.unparse(kw.value) for kw in call.keywords}
        for call in _calls(handler, "JSONResponse")
    ]
    # The HTTPException's own response, not the non-HTTP fallback's 500.
    (answer,) = [kw for kw in responses if kw.get("status_code") == "exc.status_code"]
    assert answer.get("headers") == "exc.headers"
