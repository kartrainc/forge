# ADR-018: Overload protection for the gatekeeper

- Status: Proposed
- Author: forge team
- Date: 2026-12-17
- Scope: the gatekeeper template's `src/app/middleware/admission.py` (new),
  `src/app/main.py`, `src/app/core/errors.py`, `src/app/gatekeeper/redis.py`,
  `src/app/gatekeeper/config.py`, `src/app/gatekeeper/metrics.py` and its
  `README.md`
- Related: [[ADR-017]] (its "not addressed": the Redis pool and the in-memory
  fallback)

## Context

The gatekeeper's `/auth` answers Traefik's ForwardAuth for every request, in
one uvicorn process per replica. A load test of `kartrainc/kartra-ai`'s
console measured two replicas of 500m CPU:

- At about 45 `/auth` a second, a request cost about 7 ms of CPU and the p95
  was 33 ms. A process could serve about 70 a second.
- At a demand of about 180 a second, each process served about 20, not 70.
  The p50 passed 10 s, 696 requests were in flight, memory grew from 83 to
  257 MiB and CPU throttling reached 72%. 67% of the clients' requests failed.
  Traefik answered 500 itself after about 30 s, while the gatekeeper's own
  metrics recorded only late 200s.

The process did not run out of CPU for the requests it was given; it spent it
on requests nobody was waiting for:

- **It admits everything.** Nothing bounds the requests in flight, so the
  event loop juggles hundreds of tasks.
- **The Redis pool is unbounded.** `redis.from_url` opens a connection for
  each request waiting for one: after the test each process still held about
  650 connections. Each was opened, with its handshake, when the CPU was
  already the bottleneck.
- **Abandoned requests are finished.** Nothing stops a request the caller has
  given up on; it still reads the session, verifies the token and signs the
  internal one.
- **No Redis timeouts.** A stuck operation waits forever.

Adding the missing timeouts alone would make it worse. `ResilientRedis` takes
any `ConnectionError`, `TimeoutError` or `OSError` as an outage and switches
the whole process to its in-memory store, where no session exists: under load,
a full pool or a timed-out operation would sign every user out.

## Decision

1. **Admission.** A pure ASGI middleware, outermost among the application's,
   admits `GATEKEEPER_MAX_IN_FLIGHT` ForwardAuth checks at once (default 32),
   and as many of the other requests in separate slots, so sign-ins waiting on
   a stalled Keycloak cannot take the slots of `/auth`. The next one gets
   503 `{"code": "overloaded"}` with `Retry-After: 1` without
   reaching the application. `/api/v1/live`, `/api/v1/ready`, `/metrics` and
   `/auth/jwks` are always admitted, so probes do not fail a busy process:
   `/auth/jwks` is the probe of the shipped charts and compose file, and the
   backends' key source; it serves the in-memory key set and touches no
   Redis.
2. **A time budget for ForwardAuth.** An admitted `/auth` runs under
   `asyncio.timeout(GATEKEEPER_AUTH_BUDGET_SECONDS)` (default 2). Past it
   the work stops at its next await and the answer is the same 503, unless an
   answer has started; a `TimeoutError` the application raises itself is not
   the budget and propagates. A budget that runs out after the answer has
   started ends the request with an incomplete answer, which Traefik turns
   into a 500 (counted as `budget`); `/auth` answers in one piece at its end,
   so this is rare.
   - The budget must be longer than `REDIS_POOL_TIMEOUT_SECONDS +
     REDIS_SOCKET_TIMEOUT_SECONDS`, or it cuts `/auth` before Redis times out
     and the outage rule (4) never sees those timeouts; the settings refuse a
     shorter one.
   - Only `/auth`: it is the traffic Traefik abandons. Sign-in, sign-out and
     the API-key routes make Keycloak calls that must not be cut half way (an
     organization created without its member, a code exchanged but not
     stored), and they are few; they count towards their own slots.
   - A token refresh inside `/auth` cut after Keycloak answered and before the
     session is stored repeats on the next request with the same refresh
     token, because the generated realm leaves `revokeRefreshToken` off
     (Keycloak's default). This depends on that setting: a project that turns
     revocation on makes every refresh single-use, and a refresh the budget
     cuts signs that user out.
3. **A bounded Redis pool with timeouts.** A `BlockingConnectionPool` of
   `2 × GATEKEEPER_MAX_IN_FLIGHT + 4` connections (a request uses at most one
   at a time, in both slot sets, so `/auth` never waits on the other routes'
   connections; four for reconnects and probes), a wait of
   `REDIS_POOL_TIMEOUT_SECONDS` (0.5) for a free one, and
   `REDIS_SOCKET_TIMEOUT_SECONDS` (1) and `REDIS_CONNECT_TIMEOUT_SECONDS`
   (0.5).
4. **Overload is not an outage.**
   - A full pool raises `RedisBusy`, by its own type (the pool translates the
     timeout it waited on), not by the text of the `ConnectionError`.
   - A timed-out operation raises `RedisBusy` for
     `REDIS_OUTAGE_AFTER_SECONDS` (5), counted from the first timeout since
     Redis last answered; an answer, or a gap of that long between two
     timeouts, starts the count again. A single timeout never falls back on
     its own.
   - `RedisBusy` keeps the live store and answers the same 503 through a
     generated exception handler.
   - A refused or lost connection, or timeouts that go on for
     `REDIS_OUTAGE_AFTER_SECONDS` with no answer and no such gap, switch to the in-memory store as before,
     counted by `gatekeeper_redis_fallback_total`.
5. **One counter.** `gatekeeper_overload_refusals_total{reason}`, with
   `reason` `in_flight`, `budget` or `redis_busy`.

The middleware is pure ASGI, unlike the template's other middleware
(`BaseHTTPMiddleware`), as the services' `ContentSizeLimitMiddleware` already
is: it adds no task per request, and it refuses only before the application
has started its answer, so it cannot send a second one.

## Alternatives considered

- **uvicorn's `limit_concurrency`.** It counts open connections as well as
  tasks, and Traefik keeps idle keep-alive connections open to the
  gatekeeper: a quiet process would refuse requests.
- **More replicas, or more CPU per replica.** The test's processes were not
  short of CPU for their work; they spent it on queued and abandoned requests.
  More of them would collapse the same way at a higher demand, at a higher
  cost.
- **Detecting the client's disconnect.** ASGI has no cheap check: for a GET,
  `receive()` waits until the client disconnects, so it needs a task per
  request. The budget, with the bound on requests in flight, limits the
  abandoned work instead.
- **Timeouts without changing the fallback.** Every full pool or slow answer
  would switch the process to its empty in-memory store and sign everyone
  out.
- **Telling a full pool by the `ConnectionError`'s text.** redis-py raises the
  same type for a refused connection; the text is not a contract.

## Consequences

- Under overload a client gets 503 with `Retry-After` within milliseconds,
  instead of a 500 from Traefik after 30 s. A frontend should retry it.
- A process keeps serving its capacity past it; demand above it is refused,
  not queued. This does not make a request cheaper: what one costs is a
  separate change.
- At most `2 × GATEKEEPER_MAX_IN_FLIGHT + 4` Redis connections a process.
- The template requires redis-py 8.1.0 or later: `Redis.from_pool`, and a
  blocking pool that chains the timeout it waited on.
- A Redis that answers slowly no longer signs users out; one that stops
  answering for `REDIS_OUTAGE_AFTER_SECONDS` still falls back as before.
- A refused request writes no access log line; the counter records it.
- `ResilientRedis` takes the pool's size and timeouts as keyword arguments
  with the same defaults, so its callers and tests keep working.

## References

- [ADR-017](ADR-017-a-rate-limit-key-port-for-the-gatekeeper.md)
- `tests/test_gatekeeper_overload.py`, `tests/runtime/gatekeeper_contract.py`
