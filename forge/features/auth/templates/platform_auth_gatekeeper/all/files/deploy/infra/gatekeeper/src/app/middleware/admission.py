"""Admission control: a process takes only the requests it can serve in time.

Past ``max_in_flight`` requests at once, or past a request's time budget, the
answer is 503 with ``Retry-After`` at once, instead of a queue that keeps
growing while the caller (Traefik's ForwardAuth) has already given up. The
liveness, readiness and metrics probes are always admitted.

Pure ASGI, like the services' ``ContentSizeLimitMiddleware``: it adds no task
per request, and it refuses only before the application has started its
answer, so it never sends a second one.
"""

from __future__ import annotations

import asyncio
import json

from starlette.types import ASGIApp, Message, Receive, Scope, Send

from app.gatekeeper.metrics import OVERLOAD_REFUSALS

EXEMPT_PATHS = frozenset({"/api/v1/live", "/api/v1/ready", "/metrics"})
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

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http" or scope["path"] in EXEMPT_PATHS:
            await self.app(scope, receive, send)
            return
        if self.in_flight >= self.max_in_flight:
            OVERLOAD_REFUSALS.labels(reason="in_flight").inc()
            await send_overloaded(send)
            return

        started = False

        async def tracked_send(message: Message) -> None:
            nonlocal started
            if message["type"] == "http.response.start":
                started = True
            await send(message)

        self.in_flight += 1
        try:
            async with asyncio.timeout(self.budget_seconds):
                await self.app(scope, receive, tracked_send)
        except TimeoutError:
            OVERLOAD_REFUSALS.labels(reason="budget").inc()
            if not started:
                await send_overloaded(send)
        finally:
            self.in_flight -= 1
