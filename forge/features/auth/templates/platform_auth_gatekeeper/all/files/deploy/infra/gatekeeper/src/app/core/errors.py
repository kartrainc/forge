import json
import logging

from fastapi import Request, status
from fastapi.responses import JSONResponse, Response
from pydantic import BaseModel
from starlette.exceptions import HTTPException as StarletteHTTPException

logger = logging.getLogger("app.errors")

# The first reconnect attempt runs a second after Redis is lost.
UNAVAILABLE_RETRY_AFTER_SECONDS = 2
UNAVAILABLE_BODY = json.dumps({"code": "unavailable"}).encode()


class Error(BaseModel):
    """Standard error response model."""

    message: str
    type: str
    detail: dict | None = None


# --- Exception Handlers ---


def _log_error(request: Request, exc: Exception, status_code: int) -> None:
    error_details = {
        "method": request.method,
        "path": request.url.path,
        "status_code": status_code,
        "error_type": exc.__class__.__name__,
        "message": str(exc),
    }
    logger.error("Request Failed: %s", error_details)


def http_exception_handler(request: Request, exc: Exception) -> JSONResponse:
    _log_error(request, exc, getattr(exc, "status_code", 500))
    if not isinstance(exc, StarletteHTTPException):
        return JSONResponse(
            status_code=500,
            content=Error(
                message="Internal Server Error", type="HTTPException"
            ).model_dump(),
        )
    # The exception's headers reach the client: a 429's Retry-After and
    # rate-limit headers, a 405's Allow.
    return JSONResponse(
        status_code=exc.status_code,
        content=Error(
            message=str(exc.detail),
            type="HTTPException",
            detail={"code": exc.status_code},
        ).model_dump(),
        headers=exc.headers,
    )


def validation_exception_handler(request: Request, exc: Exception) -> JSONResponse:
    _log_error(request, exc, 422)
    errors_callable = getattr(exc, "errors", None)
    raw_errors = errors_callable() if callable(errors_callable) else []
    errors = {f"{err['msg']}: {err['type']} {err['loc']}" for err in raw_errors}
    return JSONResponse(
        status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
        content=Error(
            message=f"Validation Error: {', '.join(errors)}",
            type="ValidationError",
            detail={"errors": list(errors)},
        ).model_dump(),
    )


async def redis_unavailable_handler(request: Request, exc: Exception) -> Response:
    """Redis is down and the request needs state another replica must read
    (``RedisUnavailable``): 503 with ``Retry-After``, counted, never answered
    from this process's memory."""
    from app.gatekeeper.metrics import REDIS_UNAVAILABLE_REFUSALS

    REDIS_UNAVAILABLE_REFUSALS.inc()
    return Response(
        UNAVAILABLE_BODY,
        status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
        media_type="application/json",
        headers={"Retry-After": str(UNAVAILABLE_RETRY_AFTER_SECONDS)},
    )


def global_exception_handler(request: Request, exc: Exception) -> JSONResponse:
    _log_error(request, exc, 500)
    return JSONResponse(
        status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
        content=Error(
            message="Internal Server Error",
            type="ServerException",
        ).model_dump(),
    )


async def redis_busy_handler(request: Request, exc: Exception) -> Response:
    """No Redis answer in time (``RedisBusy``): overload, not an error to log
    per request. 503 with ``Retry-After``, counted by reason."""
    from app.gatekeeper.metrics import OVERLOAD_REFUSALS
    from app.middleware.admission import OVERLOADED_BODY, RETRY_AFTER_SECONDS

    OVERLOAD_REFUSALS.labels(reason="redis_busy").inc()
    return Response(
        OVERLOADED_BODY,
        status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
        media_type="application/json",
        headers={"Retry-After": str(RETRY_AFTER_SECONDS)},
    )
