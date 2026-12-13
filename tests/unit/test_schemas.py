"""Unit tests for backend.api.schemas.

Covers: the response envelope shape (API_SPECIFICATION.md §6) and
request validation on ChatRequest.
"""

from __future__ import annotations

import pytest
from pydantic import ValidationError

from backend.api.schemas import (
    ApiError,
    ApiErrorResponse,
    ApiResponse,
    ChatRequest,
    ChatResponse,
    HealthResponse,
)


class TestApiResponseEnvelope:
    def test_success_envelope_has_documented_shape(self) -> None:
        payload = ChatResponse(message="hi", correlation_id="abc")
        envelope = ApiResponse[ChatResponse](data=payload)

        dumped = envelope.model_dump()
        assert dumped == {
            "success": True,
            "data": {"message": "hi", "correlation_id": "abc"},
            "metadata": {},
            "message": None,
        }

    def test_error_envelope_has_documented_shape(self) -> None:
        envelope = ApiErrorResponse(
            error=ApiError(code="NOT_FOUND", message="Conversation not found.")
        )

        assert envelope.model_dump() == {
            "success": False,
            "error": {
                "code": "NOT_FOUND",
                "message": "Conversation not found.",
                "details": None,
            },
        }

    def test_success_defaults_to_true(self) -> None:
        payload = HealthResponse(status="healthy", services={"api": "healthy"})
        envelope = ApiResponse[HealthResponse](data=payload)

        assert envelope.success is True

    def test_error_defaults_to_false(self) -> None:
        envelope = ApiErrorResponse(error=ApiError(code="INTERNAL_ERROR", message="boom"))

        assert envelope.success is False


class TestChatRequestValidation:
    def test_accepts_nonempty_message(self) -> None:
        request = ChatRequest(message="salom")
        assert request.message == "salom"

    def test_rejects_empty_message(self) -> None:
        with pytest.raises(ValidationError):
            ChatRequest(message="")

    def test_rejects_missing_message(self) -> None:
        with pytest.raises(ValidationError):
            ChatRequest.model_validate({})
