"""Maps normalized provider/budget errors to HTTP responses and WS
error codes — one table, used by both transports, so a given error
category always gets the same status/code regardless of which endpoint
raised it.

Standard error response shape per ERROR_HANDLING.md §18; callers must
never see a raw exception or stack trace (§20).
"""

from __future__ import annotations

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse

from backend.api.schemas import ApiError, ApiErrorResponse
from backend.core.llm_exceptions import (
    LLMAuthenticationError,
    LLMInvalidRequestError,
    LLMNetworkError,
    LLMProviderError,
    LLMProviderUnavailableError,
    LLMRateLimitError,
    LLMTimeoutError,
)
from backend.services.budget import BudgetExceededError

# Shared by the HTTP exception handlers below and the WS route's error
# messages (backend/api/routes.py) — one place mapping each normalized
# error type to an HTTP status + a stable error code.
ERROR_STATUS_AND_CODE: dict[type[Exception], tuple[int, str]] = {
    LLMAuthenticationError: (503, "PROVIDER_AUTH_ERROR"),
    LLMTimeoutError: (504, "PROVIDER_TIMEOUT"),
    LLMRateLimitError: (429, "PROVIDER_RATE_LIMIT"),
    LLMNetworkError: (503, "PROVIDER_NETWORK_ERROR"),
    LLMInvalidRequestError: (400, "INVALID_REQUEST"),
    LLMProviderUnavailableError: (503, "PROVIDER_UNAVAILABLE"),
    BudgetExceededError: (429, "BUDGET_EXCEEDED"),
}
_DEFAULT_STATUS_AND_CODE = (503, "PROVIDER_UNAVAILABLE")


def status_and_code_for(exc: Exception) -> tuple[int, str]:
    return ERROR_STATUS_AND_CODE.get(type(exc), _DEFAULT_STATUS_AND_CODE)


def register_error_handlers(app: FastAPI) -> None:
    """Register FastAPI exception handlers for the REST path.

    The WS path can't use these (no HTTP response to return over an
    open socket) — ``build_ws_router`` catches the same exception types
    directly and sends a ``backend.api.ws_protocol.ErrorMessage``
    instead, using ``status_and_code_for()`` for the same code mapping.
    """

    @app.exception_handler(LLMProviderError)
    async def _llm_provider_error_handler(_request: Request, exc: LLMProviderError) -> JSONResponse:
        status_code, code = status_and_code_for(exc)
        return _error_response(status_code, code, str(exc))

    @app.exception_handler(BudgetExceededError)
    async def _budget_exceeded_handler(_request: Request, exc: BudgetExceededError) -> JSONResponse:
        status_code, code = status_and_code_for(exc)
        return _error_response(status_code, code, exc.reason)


def _error_response(status_code: int, code: str, message: str) -> JSONResponse:
    body = ApiErrorResponse(error=ApiError(code=code, message=message))
    return JSONResponse(status_code=status_code, content=body.model_dump())
