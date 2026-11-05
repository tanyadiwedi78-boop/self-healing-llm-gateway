from fastapi import APIRouter, Depends, Response

from app.core.config import get_settings
from app.core.exceptions import InvalidRequestError, RequestTooLargeError
from app.middleware.auth import get_metadata
from app.schemas.metadata import RequestMetadata
from app.schemas.requests import ChatRequest
from app.schemas.responses import ChatCompletionResponse
from app.services.gateway_service import handle_chat

router = APIRouter(prefix="/v1")


def check_size(body):
    settings = get_settings()

    if len(body.messages) > settings.max_messages:
        raise RequestTooLargeError(f"Too many messages (max {settings.max_messages}).")

    total_chars = sum(len(message.content) for message in body.messages)
    if total_chars > settings.max_request_chars:
        raise RequestTooLargeError(f"Request too large (max {settings.max_request_chars} characters).")


@router.post("/chat/completions", response_model=ChatCompletionResponse)
async def chat_completions(
    body: ChatRequest,
    response: Response,
    meta: RequestMetadata = Depends(get_metadata),
):
    check_size(body)

    if body.stream:
        raise InvalidRequestError("Streaming is not supported yet.")

    result = await handle_chat(body, meta)

    response.headers["X-Gateway-Provider"] = result.gateway_metadata.provider
    return result