# src/app/gatekeeper/metrics.py
"""
Prometheus metrics for the Gatekeeper service.

Defines custom counters and histograms that capture business-level
observability:

* **Authentication outcomes** — per-tenant, per-method (jwt / api_key),
  per-status (success / failed / expired / redirected).
* **Rate-limit rejections** — per-tenant 429 events.
* **Rate-limit decisions** — admitted, refused and identity-refused
  requests by the rate-limit key's name, without a tenant label.
* **Auth request latency** — histogram bucketed for the ``/auth``
  critical path.
* **API key management** — counters for create / revoke operations.

All metrics are exposed via ``GET /metrics`` in standard Prometheus
exposition format and scraped by the cluster Prometheus instance.
"""

from __future__ import annotations

import time as _time

from prometheus_client import Counter, Histogram

# ── Authentication events ───────────────────────────────────────────────────

AUTH_REQUESTS = Counter(
    "gatekeeper_auth_requests_total",
    "Total authentication attempts processed by /auth",
    ["tenant_id", "method", "status"],
)
"""
Labels
------
tenant_id : str
    The resolved tenant slug.
method : str
    ``"jwt"`` | ``"api_key"`` | ``"none"``
status : str
    ``"success"`` | ``"failed"`` | ``"expired_refreshed"`` |
    ``"redirected"`` | ``"rate_limited"`` | ``"invalid_key"`` |
    ``"csrf_rejected"`` | ``"error"`` | ``"rate_limit_identity"`` |
    ``"session_idle_expired"`` | ``"session_absolute_expired"`` |
    ``"session_extended"``

    ``rate_limit_identity`` — the rate-limit key function refused the
    request's identity (``RateLimitIdentityError``, a 403).

    The three ``session_*`` statuses are emitted by the BFF inactivity
    timeout flow (see ``server_session.py``):

    * ``session_idle_expired`` — ``/auth`` saw a session row whose
      ``:active`` key has expired (idle timeout fired). Distinct from
      ``redirected`` (no cookie at all) so dashboards can surface
      "users idling out" separately from "users without an auth cookie".
    * ``session_absolute_expired`` — ``/auth`` saw a session row whose
      ``:body`` key has expired (absolute cap fired). Operators tune
      the absolute window by watching this rate.
    * ``session_extended`` — ``POST /auth/session`` succeeded; user
      activity refreshed the idle TTL. Volume tracks the "how active
      are users" signal.
"""

# ── Rate-limit rejections ──────────────────────────────────────────────────

RATE_LIMIT_REJECTIONS = Counter(
    "gatekeeper_rate_limit_rejections_total",
    "Total HTTP 429 responses due to tenant quota limits",
    ["tenant_id"],
)

RATE_LIMIT_DECISIONS = Counter(
    "gatekeeper_rate_limit_decisions_total",
    "Rate-limit decisions of /auth, by the key's name and the decision",
    ["key", "decision"],
)
"""
Labels
------
key : str
    The name of the key the request was counted under
    (``RateLimitKey.name``: ``"tenant"`` by default), or for
    ``identity_refused`` the ``RateLimitIdentityError``'s ``name``. Low
    cardinality by construction: no tenant or user label.
decision : str
    ``"admitted"`` | ``"refused"`` (a 429) | ``"identity_refused"`` (the
    key function raised ``RateLimitIdentityError``: a 403)
"""

# ── Auth latency ───────────────────────────────────────────────────────────

AUTH_LATENCY = Histogram(
    "gatekeeper_auth_duration_seconds",
    "Latency of the /auth endpoint in seconds",
    ["tenant_id", "method"],
    buckets=(0.001, 0.005, 0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1.0),
)

# ── Redis resilience ───────────────────────────────────────────────────────

REDIS_FALLBACK_EVENTS = Counter(
    "gatekeeper_redis_fallback_total",
    "Times the service fell back from Redis to in-memory persistence",
)
"""
Incremented by ``ResilientRedis`` once per switch to the in-memory store: a
failed connection at startup, or the first failed operation on any path
(sessions, the rate limiter's pipeline, …). Operations served from memory
while the fallback lasts are not counted again. No labels: the series is
exported, at 0, from the start.
"""

REDIS_RECONNECTIONS = Counter(
    "gatekeeper_redis_reconnections_total",
    "Successful Redis reconnections after a fallback period",
)
"""Incremented by ``ResilientRedis``'s reconnect loop once per recovery."""

REDIS_UNAVAILABLE_REFUSALS = Counter(
    "gatekeeper_redis_unavailable_refusals_total",
    "Requests refused with 503 because Redis was down and they needed shared state",
)
"""
Incremented once per request refused with
:class:`app.gatekeeper.redis.RedisUnavailable`: a sign-in's state, a session,
a delegation grant, an API key, the own-organization lock or a tenant route,
which are never read from or written to the in-memory store.
"""

# ── Overload ───────────────────────────────────────────────────────────────

OVERLOAD_REFUSALS = Counter(
    "gatekeeper_overload_refusals_total",
    "Requests refused with 503 because the process was overloaded",
    ["reason"],
)
"""
Labels
------
reason : str
    ``in_flight``: the process already served ``GATEKEEPER_MAX_IN_FLIGHT``
    requests; ``budget``: the request ran past
    ``GATEKEEPER_AUTH_BUDGET_SECONDS``; ``redis_busy``: no Redis answer in
    time (:class:`app.gatekeeper.redis.RedisBusy`).
"""

# ── API-key management ─────────────────────────────────────────────────────

APIKEY_OPERATIONS = Counter(
    "gatekeeper_apikey_operations_total",
    "API key lifecycle operations",
    ["tenant_id", "operation"],
)
"""
Labels
------
operation : str
    ``"created"`` | ``"revoked"`` | ``"listed"``
"""


# ── Auth metrics recorder ─────────────────────────────────────────────────


class AuthMetricsRecorder:
    """
    Tracks auth timing and outcome for a single ``/auth`` request.

    Eliminates the repeated metric-recording boilerplate in the auth
    endpoint by centralising the ``AUTH_REQUESTS`` counter and
    ``AUTH_LATENCY`` histogram updates in one place.
    """

    def __init__(self, tenant: str, method: str = "none") -> None:
        self.tenant = tenant
        self.method = method
        self._t0 = _time.monotonic()

    def record(self, status: str) -> None:
        """Increment the auth counter and observe latency."""
        AUTH_REQUESTS.labels(
            tenant_id=self.tenant, method=self.method, status=status
        ).inc()
        AUTH_LATENCY.labels(tenant_id=self.tenant, method=self.method).observe(
            _time.monotonic() - self._t0
        )
