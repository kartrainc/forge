"""Admission control: a process takes only the requests it can serve in time.

Past ``max_in_flight`` requests at once, or past the time budget of a
ForwardAuth check, the answer is 503 with ``Retry-After`` at once, instead of
a queue that keeps growing while Traefik has already given up. The liveness,
readiness and metrics probes, and ``/auth/jwks`` (the shipped charts' and
compose file's probe, and the backends' key source; it serves the in-memory
key set), are always admitted. Only ``/auth`` has a budget:
sign-in, sign-out and the API-key routes make Keycloak calls that must not be
cut half way (an organization created without its member, a code exchanged
but not stored), and they are few. They have their own ``max_in_flight``
slots, so a stalled Keycloak cannot take the slots of ``/auth``.

Pure ASGI, like the services' ``ContentSizeLimitMiddleware``: it adds no task
per request, and it refuses only before the application has started its
answer, so it never sends a second one.
"""

from __future__ import annotations

import asyncio
import json

from starlette.types import ASGIApp, Message, Receive, Scope, Send

from app.gatekeeper.metrics import OVERLOAD_REFUSALS

EXEMPT_PATHS = frozenset({"/api/v1/live", "/api/v1/ready", "/metrics", "/auth/jwks"})
BUDGETED_PATHS = frozenset({"/auth"})
RETRY_AFTER_SECONDS = 1
OVERLOADED_BODY = json.dumps({"code": "overloaded"}).encode()


async def send_overloaded(send: Send) -> None:
    await send(
        {
            "type": "http.response.start",
            "status": 503,
            "headers": [
                (b"content-type", b"application/json"),
                (b"content-length", str(len(OVERLOADED_BODY)).encode()),
                (b"retry-after", str(RETRY_AFTER_SECONDS).encode()),
            ],
        }
    )
    await send({"type": "http.response.body", "body": OVERLOADED_BODY})


class AdmissionMiddleware:
    def __init__(self, app: ASGIApp, *, max_in_flight: int, budget_seconds: float) -> None:
        self.app = app
        self.max_in_flight = max_in_flight
        self.budget_seconds = budget_seconds
        # One event loop per process: no lock needed.
        self.in_flight = 0
        self.other_in_flight = 0

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http" or scope["path"] in EXEMPT_PATHS:
            await self.app(scope, receive, send)
            return
        budgeted = scope["path"] in BUDGETED_PATHS
        if (self.in_flight if budgeted else self.other_in_flight) >= self.max_in_flight:
            OVERLOAD_REFUSALS.labels(reason="in_flight").inc()
            await send_overloaded(send)
            return

        if not budgeted:
            self.other_in_flight += 1
            try:
                await self.app(scope, receive, send)
            finally:
                self.other_in_flight -= 1
            return
        self.in_flight += 1
        try:
            await self._within_budget(scope, receive, send)
        finally:
            self.in_flight -= 1

    async def _within_budget(self, scope: Scope, receive: Receive, send: Send) -> None:
        started = False

        async def tracked_send(message: Message) -> None:
            nonlocal started
            if message["type"] == "http.response.start":
                started = True
            await send(message)

        try:
            async with asyncio.timeout(self.budget_seconds) as budget:
                await self.app(scope, receive, tracked_send)
        except TimeoutError:
            if not budget.expired():
                raise
            OVERLOAD_REFUSALS.labels(reason="budget").inc()
            if not started:
                await send_overloaded(send)
