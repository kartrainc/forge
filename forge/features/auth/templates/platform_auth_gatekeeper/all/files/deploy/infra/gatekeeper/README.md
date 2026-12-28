# Gatekeeper

OIDC ForwardAuth middleware for Traefik. Validates JWT tokens from Keycloak
and forwards user identity headers to backend services.

## Headers Forwarded

| Header | Description |
|--------|-------------|
| `X-Gatekeeper-User-Id` | Keycloak subject UUID |
| `X-Gatekeeper-Email` | User email address |
| `X-Gatekeeper-Tenant` | Tenant/realm identifier |
| `X-Gatekeeper-Roles` | Comma-separated realm roles |
| `X-Gatekeeper-Auth-Method` | Authentication method used |

## Rate limits

`/auth` counts each admitted request in a fixed one-minute window in Redis,
`ratelimit:<key>:<window>`. By default the key is the verified tenant (the
session's, the API key's, the test bypass's) and the quota is the tenant's tier
(`tenant_tier:<tenant>`), else the host's `rate_limit` (`DEFAULT_RATE_LIMIT`,
600). A request over the quota gets a 429; refused requests are counted too.
Around a window's boundary a client can be admitted up to twice its quota
within 60 seconds.

Every answer carries `X-RateLimit-Limit`, `X-RateLimit-Remaining`,
`X-RateLimit-Reset`, `RateLimit-Policy: "<name>";q=<quota>;w=60` and
`RateLimit: "<name>";r=<remaining>;t=<seconds to reset>`. A 429 also carries
`Retry-After`, the seconds to the window's end.
`gatekeeper_rate_limit_decisions_total{key, decision}` counts `admitted`,
`refused` and `identity_refused` decisions by the key's name, with no tenant
label. While Redis cannot be reached, counting falls back to each process's
memory, so a quota holds per replica; `gatekeeper_redis_fallback_total` counts
each switch to memory and `gatekeeper_redis_reconnections_total` each recovery.

**The key is a port.** A project chooses the bucket, and optionally its quota,
by registering a key function from its composition root, at import time
(`app.gatekeeper.ratelimit`):

```python
from hashlib import sha256

from app.gatekeeper.ratelimit import (
    RateLimitIdentityError,
    RateLimitKey,
    RateLimitSubject,
    set_rate_limit_key,
    tenant_key,
)


def per_user(subject: RateLimitSubject) -> RateLimitKey:
    if subject.auth_method != "jwt":  # API keys and the test bypass keep the tenant's bucket
        return tenant_key(subject)
    issuer, user = subject.claims.get("iss"), subject.claims.get("sub")
    if not isinstance(issuer, str) or not issuer or not isinstance(user, str) or not user:
        raise RateLimitIdentityError("no issuer or subject", name="user")  # 403
    digest = sha256(f"{issuer}\n{user}".encode()).hexdigest()
    return RateLimitKey(f"user:{digest}", limit=300, name="user")


set_rate_limit_key(per_user)
```

- `RateLimitSubject` holds what `/auth` verified: `tenant_id`, `auth_method`
  (`jwt`, `api_key` or `test_bypass`), `claims` (the verified token's payload,
  the refreshed token's on the refresh path, or the synthetic payload of an API
  key or the bypass; a read-only deep copy, in which nested mappings are
  read-only and lists are tuples), `host` and `default_limit` (the host's
  `rate_limit`).
- `RateLimitKey(key, limit=None, name="tenant")`: `limit=None` keeps the
  tenant's quota; a limit must be a positive integer. `name` is the metric label
  and the `RateLimit-Policy` item: keep it low-cardinality.
- A key function may be `async`. `RateLimitIdentityError` answers 403
  `{"code": "rate_limit_identity"}`; any other exception, or a result that is
  not a valid `RateLimitKey`, is a 500, never an admission.
- `set_rate_limit_key(None)` restores the default, `tenant_key`.

## Overload

A process admits `GATEKEEPER_MAX_IN_FLIGHT` ForwardAuth checks (`/auth`) at
once (32), each within `GATEKEEPER_AUTH_BUDGET_SECONDS` (2). Its other
requests have as many slots of their own and no budget: their Keycloak calls
must finish, and a stalled Keycloak cannot take the slots of `/auth`. A request past
either limit gets 503
`{"code": "overloaded"}` with `Retry-After: 1` at once, instead of waiting in a
queue the caller has stopped waiting for; ForwardAuth passes it to the client.
`/api/v1/live`, `/api/v1/ready`, `/metrics` and `/auth/jwks` (the charts' and
compose file's probe) are always admitted. The budget must be longer than
`REDIS_POOL_TIMEOUT_SECONDS + REDIS_SOCKET_TIMEOUT_SECONDS`. Size the
limit to what a process serves in the latency you accept: its requests a
second times the seconds a request may wait.

Redis takes at most 2 × `GATEKEEPER_MAX_IN_FLIGHT` + 4 connections a process,
one at a time per admitted request in both slot sets.
An operation waits `REDIS_POOL_TIMEOUT_SECONDS` (0.5) for a free one and takes
at most `REDIS_SOCKET_TIMEOUT_SECONDS` (1); opening a connection,
`REDIS_CONNECT_TIMEOUT_SECONDS` (0.5). Overload is not an outage: a full pool,
or a timeout within `REDIS_OUTAGE_AFTER_SECONDS` (5) of the first one since
Redis last answered, answers 503 the same way and keeps every session. A
refused or lost connection, or timeouts that go on that long with no answer
and no gap that long between them, switch to the in-memory store as before.
`gatekeeper_overload_refusals_total{reason}` counts the 503s: `in_flight`,
`budget` or `redis_busy`.

A pooled connection the server closed, or one idle for more than a second that
fails a `PING`, is replaced before use; a command is never sent twice. State
another replica reads never goes to memory: while Redis cannot be reached,
sign-in state, sessions, delegation grants, API keys, the own-organization lock
and tenant routes answer 503 `{"code": "unavailable"}` with `Retry-After: 2`,
counted by `gatekeeper_redis_unavailable_refusals_total`, until the reconnect
loop finds Redis again (within 5 s). Rate-limit counters and the
internal-token cache keep the in-memory fallback.

## Development

```bash
uv sync
uv run gatekeeper server run
```
