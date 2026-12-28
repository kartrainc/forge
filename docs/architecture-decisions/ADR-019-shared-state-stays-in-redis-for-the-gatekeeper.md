# ADR-019: Shared state stays in Redis for the gatekeeper

- Status: Proposed
- Author: forge team
- Date: 2026-12-28
- Scope: the gatekeeper template's `src/app/gatekeeper/redis.py`,
  `src/app/gatekeeper/routes.py`, `src/app/gatekeeper/apikeys.py`,
  `src/app/gatekeeper/tenant_config.py`, `src/app/gatekeeper/metrics.py`,
  `src/app/core/lifecycle.py`, `src/app/core/errors.py`, `src/app/main.py`
  and its `README.md`
- Related: [[ADR-018]] (the bounded pool and "overload is not an outage")

## Context

A load test of `kartrainc/kartra-ai` on two gatekeeper replicas failed its
first sign-ins with 400 "Invalid or expired state". The Redis pod had been
recreated a day earlier:

- One replica still held pooled connections to the old pod. Its first
  command on one of them raised `ConnectionError`.
- `ResilientRedis` took that as an outage and switched the whole process to
  its in-memory store, although Redis was up.
- The sign-in had stored its OIDC state through the other replica, in Redis.
  The callback reached the switched replica, which looked in its own memory
  and found nothing.

Two things went wrong:

- **A closed connection is not retried.** ADR-018 builds the client with
  `Redis.from_pool`. redis-py gives connections the client's retry
  (exponential with jitter, three attempts) only when the client builds its
  own pool; a pool's own connections get `Retry(NoBackoff(), 0)`. The first
  command on a socket the server closed fails, though a new connection would
  answer.
- **State other replicas read falls back to one process's memory.** OIDC
  state, server sessions, delegation grants, API-key records, the
  own-organization lock and tenant routes are written by one replica and
  read by another. In memory they are invisible to the others: a sign-in
  started on one replica fails on the next, a session issued in memory is
  lost at the next switch back, a lock held in memory locks nothing, and an
  API key revoked in memory still works on the other replicas.

## Decision

1. **One retry on a lost connection.** The pool's connections get
   `Retry(NoBackoff(), 1, supported_errors=(redis.ConnectionError,))`: a
   command whose connection was closed is sent again once, on a new
   connection, at once. A timeout is not retried: under ADR-018 it is
   overload (`RedisBusy`), and a retry would double the load that caused it.
2. **A `shared` view that never falls back.** `ResilientRedis.shared` has
   the same commands and pipeline, run on the same connection and the same
   outage rules, but while Redis cannot be reached it raises
   `RedisUnavailable` instead of reading or writing memory. A pipeline that
   loses Redis while executing is not replayed in memory.
3. **What uses it.** OIDC state (`_store_auth_state`, `_pop_auth_state`),
   the own-organization lock, API keys, tenant routes
   (`resolve_tenant_config`), `ServerSessionStore` and
   `DelegationGrantStore`. Rate-limit counters and `InternalTokenCache`
   keep the fallback: a quota per replica, or a token minted again, is
   correct, only less efficient.
4. **503, not 500.** A generated exception handler answers
   `RedisUnavailable` with 503 `{"code": "unavailable"}` and
   `Retry-After: 2`, counted by `gatekeeper_redis_unavailable_refusals_total`.

## Alternatives considered

- **The client's default retry.** It applies only when the client builds its
  pool, which ADR-018's bounded, blocking pool rules out; and it retries
  timeouts with backoff, which ADR-018 treats as overload.
- **Health checks on idle connections (`health_check_interval`).** A `PING`
  before a command on a connection idle past the interval. It narrows the
  window but does not close it, and adds a round trip to the hot path.
- **Sticky sessions.** Traefik would send a sign-in's callback to the replica
  that started it, but sessions, grants, keys and locks would still split
  between replicas, and a replica's restart would still lose them.
- **Keep the fallback for a single replica.** The template cannot tell how
  many replicas a project runs, and a session issued in memory is lost when
  the process switches back.

## Consequences

- A Redis pod that moves no longer switches a healthy process to memory: the
  first command on each stale connection reconnects and answers.
- While Redis is down, sign-in, sign-out, session checks, API-key routes and
  tenant routes answer 503 with `Retry-After` on every replica, instead of
  a degraded answer on some of them. A single replica no longer signs users
  in from memory during an outage.
- After an outage, shared state answers again once the reconnect loop finds
  Redis (its backoff is capped at 60 s); until then it answers 503.
- The rate limiter and the internal-token cache behave as before.
- Tests that fake Redis must give their fake a `shared` attribute.

## References

- [ADR-018](ADR-018-overload-protection-for-the-gatekeeper.md)
- `tests/test_gatekeeper_shared_state.py`, `tests/runtime/gatekeeper_contract.py`
