# src/app/gatekeeper/ratelimit.py
"""
Distributed rate limiting of ``/auth``, backed by Redis.

Uses the **atomic fixed-window counter** algorithm:
- Time is divided into 60-second windows.
- A Redis key ``ratelimit:<key>:<window>`` is incremented atomically
  via a pipeline (INCR + EXPIRE in one round-trip).
- When the counter exceeds the key's quota the Gatekeeper returns
  HTTP 429 directly, so the request never reaches the backend. A refused
  request is counted too, in its own key's window only.
- Around a window's boundary a client can be admitted up to twice its
  quota within 60 seconds: the end of one window and the start of the next.

**The key is a port** (ADR-017). ``/auth`` builds a :class:`RateLimitSubject`
from what it has verified and asks the registered key function for the
bucket (:class:`RateLimitKey`). The default, :func:`tenant_key`, is the
verified tenant with the tenant's quota (``tenant_tier:<tenant>``, else the
host's ``rate_limit``). A project registers its own function from its
composition root with :func:`set_rate_limit_key`, at import time, like
:func:`app.gatekeeper.redis.set_redis` (the gatekeeper's README has the same
example)::

    from hashlib import sha256

    from app.gatekeeper.ratelimit import (
        RateLimitIdentityError,
        RateLimitKey,
        set_rate_limit_key,
        tenant_key,
    )

    def per_user(subject):
        if subject.auth_method != "jwt":  # API keys, the bypass: the tenant's bucket
            return tenant_key(subject)
        issuer, user = subject.claims.get("iss"), subject.claims.get("sub")
        if not isinstance(issuer, str) or not issuer or not isinstance(user, str) or not user:
            raise RateLimitIdentityError("no issuer or subject", name="user")  # 403
        # A subject is unique per issuer; hash the pair, so no identifier
        # reaches a Redis key or the refusal's log line.
        digest = sha256(f"{issuer}\\n{user}".encode()).hexdigest()
        return RateLimitKey(f"user:{digest}", limit=300, name="user")

    set_rate_limit_key(per_user)

A key function that raises :class:`RateLimitIdentityError` refuses the
request (403); any other failure is an error (500), never an admission. Its
:class:`RateLimitSubject` holds a read-only deep copy of the claims.

Every answer carries ``X-RateLimit-*`` and the structured ``RateLimit-Policy``
and ``RateLimit`` headers (draft-ietf-httpapi-ratelimit-headers); a 429 also
carries ``Retry-After``, the seconds to the window's end.
"""

from __future__ import annotations

import copy
import inspect
import logging
import re
import time
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from types import MappingProxyType
from typing import Any

from fastapi import HTTPException

from app.gatekeeper.redis import RedisBusy, RedisUnavailable, get_redis

logger = logging.getLogger(__name__)

WINDOW_SECONDS = 60
"""Length of one fixed window, in seconds."""

# A key's name is a metric label value and a quoted item of the structured
# headers: a short token, so it can neither break a header nor fan out a series.
_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,63}")


def _frozen(value: Any) -> Any:
    """A read-only deep copy of a claim value: mappings become read-only
    mappings, lists and tuples tuples, sets frozensets; anything else that is
    not an immutable scalar is deep-copied."""
    if value is None or isinstance(value, (str, bytes, int, float)):
        return value
    if isinstance(value, Mapping):
        return MappingProxyType({key: _frozen(item) for key, item in value.items()})
    if isinstance(value, (list, tuple)):
        return tuple(_frozen(item) for item in value)
    if isinstance(value, (set, frozenset)):
        return frozenset(_frozen(item) for item in value)
    return copy.deepcopy(value)


def _check_name(name: object) -> str:
    if not isinstance(name, str) or not _NAME.fullmatch(name):
        raise ValueError(
            f"rate-limit key name must match {_NAME.pattern}, got {name!r}"
        )
    return name


@dataclass(frozen=True)
class RateLimitSubject:
    """What ``/auth`` has verified about a request, for the key function.

    Attributes
    ----------
    tenant_id:
        The verified tenant: the session's, the API key's or the test
        bypass's.
    auth_method:
        ``"jwt"`` (a browser session, the refresh path included),
        ``"api_key"`` or ``"test_bypass"``.
    claims:
        The verified Keycloak payload (``jwt``; on the refresh path, the new
        token's), or the synthetic payload the check builds for the other
        methods. A read-only deep copy: nested mappings are read-only too and
        lists are tuples, so nothing a key function does reaches the payload
        the internal token is minted from.
    host:
        The forwarded host the request was made on.
    default_limit:
        The host's ``rate_limit`` (``TenantConfig.rate_limit``).
    """

    tenant_id: str
    auth_method: str
    claims: Mapping[str, Any]
    host: str
    default_limit: int

    def __post_init__(self) -> None:
        object.__setattr__(self, "claims", _frozen(dict(self.claims)))


@dataclass(frozen=True)
class RateLimitKey:
    """The bucket a request is counted in, and its quota.

    Attributes
    ----------
    key:
        The bucket: Redis counts it under ``ratelimit:<key>:<window>``.
    limit:
        Requests per window. ``None`` takes the tenant's quota, as today:
        ``tenant_tier:<tenant_id>`` if set, else the subject's
        ``default_limit``. Otherwise a positive integer.
    name:
        The metric label and the ``RateLimit-Policy`` item name; keep it
        low-cardinality (``tenant``, ``user``), never an identifier.
    """

    key: str
    limit: int | None = None
    name: str = "tenant"

    def __post_init__(self) -> None:
        _validate_key(self)


def _validate_key(value: RateLimitKey) -> None:
    if not isinstance(value.key, str) or not value.key:
        raise ValueError(
            f"rate-limit key must be a non-empty string, got {value.key!r}"
        )
    limit = value.limit
    if limit is not None and (
        isinstance(limit, bool) or not isinstance(limit, int) or limit <= 0
    ):
        raise ValueError(
            f"rate-limit key limit must be a positive integer or None, got {limit!r}"
        )
    _check_name(value.name)


class RateLimitIdentityError(Exception):
    """Raised by a key function when the request's identity cannot be keyed.

    ``/auth`` answers 403 ``{"code": "rate_limit_identity"}`` and counts the
    refusal under ``gatekeeper_rate_limit_decisions_total{key=<name>,
    decision="identity_refused"}``. *name* is the key's name the identity
    would have had (default ``"unknown"``).
    """

    def __init__(self, *args: object, name: str = "unknown") -> None:
        super().__init__(*args)
        self.name = _check_name(name)


class RateLimitKeyError(RuntimeError):
    """A key function failed or returned something other than a valid
    :class:`RateLimitKey`. The request fails as an error (500)."""


RateLimitKeyFunction = Callable[
    [RateLimitSubject], RateLimitKey | Awaitable[RateLimitKey]
]


def tenant_key(subject: RateLimitSubject) -> RateLimitKey:
    """The default key: the verified tenant, with the tenant's quota."""
    return RateLimitKey(subject.tenant_id)


_key_function: RateLimitKeyFunction = tenant_key


def set_rate_limit_key(function: RateLimitKeyFunction | None) -> None:
    """Register the key function ``/auth`` uses; ``None`` restores
    :func:`tenant_key`. Call it from the composition root, at import time."""
    global _key_function
    if function is not None and not callable(function):
        raise TypeError(f"rate-limit key function must be callable, got {function!r}")
    _key_function = tenant_key if function is None else function


def get_rate_limit_key() -> RateLimitKeyFunction:
    """Return the registered key function (:func:`tenant_key` by default)."""
    return _key_function


async def resolve_rate_limit_key(subject: RateLimitSubject) -> RateLimitKey:
    """Ask the registered key function for *subject*'s key.

    Raises
    ------
    RateLimitIdentityError
        As raised by the key function: the request is refused (403).
    RedisBusy
        As raised by a key function that reads Redis: overload (503).
    RedisUnavailable
        As raised by a key function that reads shared state with Redis down
        (503).
    RateLimitKeyError
        For any other failure of the key function, or a result that is not a
        valid :class:`RateLimitKey`: the request fails (500).
    """
    function = _key_function
    try:
        result = function(subject)
        if inspect.isawaitable(result):
            result = await result
    except (RateLimitIdentityError, RedisBusy, RedisUnavailable):
        raise
    except Exception as exc:
        raise RateLimitKeyError(f"rate-limit key function {function!r} failed") from exc
    if not isinstance(result, RateLimitKey):
        raise RateLimitKeyError(
            f"rate-limit key function {function!r} returned {type(result).__name__}, "
            "not a RateLimitKey"
        )
    try:
        _validate_key(result)
    except ValueError as exc:
        raise RateLimitKeyError(f"rate-limit key function {function!r}: {exc}") from exc
    return result


async def get_tenant_quota(tenant_id: str, default: int) -> int:
    """
    Fetch the per-minute quota for *tenant_id* from Redis.

    Falls back to *default* if no custom tier is stored.  Tenant tiers
    are published to ``tenant_tier:<tenant_id>`` by the billing service
    on plan changes.
    """
    r = get_redis()
    raw = await r.get(f"tenant_tier:{tenant_id}")
    if raw is not None:
        try:
            return int(raw)
        except (ValueError, TypeError):
            pass
    return default


async def enforce_rate_limit(
    key: str,
    limit: int,
    *,
    name: str = "tenant",
) -> dict[str, str]:
    """
    Atomically increment *key*'s request counter for the current minute
    and enforce *limit*.

    Returns
    -------
    dict[str, str]
        Rate-limit headers to attach to the response.

    Raises
    ------
    HTTPException(429)
        When the key has exceeded its quota. Its headers add ``Retry-After``.
    """
    _check_name(name)
    r = get_redis()

    current_time = int(time.time())
    window_minute = current_time // WINDOW_SECONDS
    redis_key = f"ratelimit:{key}:{window_minute}"

    # Atomic pipeline: INCR + EXPIRE in a single round-trip
    async with r.pipeline(transaction=True) as pipe:
        pipe.incr(redis_key)
        pipe.expire(redis_key, 120)  # auto-cleanup after 2 minutes
        results = await pipe.execute()

    current_count: int = results[0]

    remaining = max(0, limit - current_count)
    reset_time = (window_minute + 1) * WINDOW_SECONDS
    reset_after = reset_time - current_time

    headers = {
        "X-RateLimit-Limit": str(limit),
        "X-RateLimit-Remaining": str(remaining),
        "X-RateLimit-Reset": str(reset_time),
        "RateLimit-Policy": f'"{name}";q={limit};w={WINDOW_SECONDS}',
        "RateLimit": f'"{name}";r={remaining};t={reset_after}',
    }

    if current_count > limit:
        logger.warning(
            "Rate limit exceeded for %s=%s (%d/%d)",
            name,
            key,
            current_count,
            limit,
        )
        raise HTTPException(
            status_code=429,
            detail=f"Too Many Requests. {name[:1].upper()}{name[1:]} quota exceeded.",
            headers={**headers, "Retry-After": str(reset_after)},
        )

    return headers
