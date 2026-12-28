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

- **A closed connection is handed out.** redis-py's pool checks a connection
  for an end of stream before handing it out, but skips the check while
  maintenance notifications are on, which is their default (`"auto"`). A
  socket to a pod that vanished without closing it shows nothing at all. The
  first command on either fails, though a new connection would answer.
- **State other replicas read falls back to one process's memory.** OIDC
  state, server sessions, delegation grants, API-key records, the
  own-organization lock and tenant routes are written by one replica and
  read by another. In memory they are invisible to the others: a sign-in
  started on one replica fails on the next, a session issued in memory is
  lost at the next switch back, a lock held in memory locks nothing, and an
  API key revoked in memory still works on the other replicas.

## Decision

1. **Check a connection before use.** When the pool hands out a connection
   it first checks it for an end of stream itself, so a connection the server
   closed is reconnected however recently it was used. A connection idle for
   more than a second (`health_check_interval=1`) also sends `PING`, for a
   server that vanished without closing it, which cannot come back within a
   second; one whose `PING` fails is reconnected. Busy connections are never
   pinged. Commands are never retried: a command whose connection drops after
   Redis ran it would run twice (a `GETDEL` would lose the sign-in's state, a
   `SET NX` would find its own lock).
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
5. **Reconnect within 5 s, however long the outage.** The reconnect loop's
   backoff is capped at 5 s, not 60 s: memory no longer hides the time until
   it finds Redis again. Its exponent is bounded (`2 ** 1024` overflowed a
   float and ended the loop after about 85 minutes at that cap), and any
   failed attempt, such as a `MISCONF` answer to `PING`, is logged and tried
   again: a loop that ended would leave shared state answering 503 until the
   process restarted, while its probes still pass.
6. **Every path gives the same 503.** The state write of `/auth/login` and a
   project's rate-limit key function let `RedisUnavailable` and `RedisBusy`
   through to their handlers, instead of a plain 503 or a 500.

## Alternatives considered

- **Retry a command on `ConnectionError`.** It replaces a closed connection
  too, but cannot tell a command Redis never received from one whose answer
  was lost: `GETDEL` and `SET NX` are not safe to repeat.
- **Ping before every command.** A round trip on every command, on the hot
  path ADR-018 made cheaper; an idle connection is the only one that can be
  stale after a restart.
- **Sticky sessions.** Traefik would send a sign-in's callback to the replica
  that started it, but sessions, grants, keys and locks would still split
  between replicas, and a replica's restart would still lose them.
- **Keep the fallback for a single replica.** The template cannot tell how
  many replicas a project runs, and a session issued in memory is lost when
  the process switches back.

## Consequences

- A Redis pod that moves no longer switches a healthy process to memory: a
  stale connection is replaced before its command is sent. A connection that
  dies while its command is in flight is still a lost connection.
- A command on a connection idle for more than a second costs one more round
  trip; under load connections are reused before that.
- While Redis is down, sign-in, sign-out, session checks, API-key routes and
  tenant routes answer 503 with `Retry-After` on every replica, instead of
  a degraded answer on some of them. A single replica no longer signs users
  in from memory during an outage.
- After an outage, shared state answers again once the reconnect loop finds
  Redis, within 5 s; until then it answers 503.
- The rate limiter and the internal-token cache behave as before.
- Tests that fake Redis must give their fake a `shared` attribute.

## References

- [ADR-018](ADR-018-overload-protection-for-the-gatekeeper.md)
- `tests/test_gatekeeper_shared_state.py`, `tests/runtime/gatekeeper_contract.py`
