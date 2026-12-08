"""Direct AI chat endpoint.

The model understands the question in any language, the backend executes
the selected MCP reporting tool, and the model answers only what was asked
from that tool's data. See ``app.services.chat`` for the full flow.
"""

from datetime import date
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field

from app.core.config import get_settings
from app.services.chat import (
    ChatNotConfiguredError,
    ChatProviderError,
    ChatService,
    ChatTurn,
    get_chat_service,
)

settings = get_settings()
router = APIRouter(prefix=f"{settings.api_v1_prefix}/chat", tags=["chat"])

Service = Annotated[ChatService, Depends(get_chat_service)]


class ChatHistoryMessage(BaseModel):
    role: Literal["user", "assistant"]
    content: str = Field(min_length=1, max_length=4000)


class ChatRequest(BaseModel):
    message: str = Field(min_length=1, max_length=2000)
    as_of_date: date | None = None
    history: list[ChatHistoryMessage] = Field(default_factory=list, max_length=20)
    source: Literal["finance", "sales", "purchase", "inventory", "tax"] | None = None
    # UI provider tab: "auto" (chain with fallback) or one specific provider.
    provider: Literal["auto", "openrouter", "ollama", "openai"] | None = None


class ChatUsageResponse(BaseModel):
    prompt_tokens: int = 0
    completion_tokens: int = 0
    total_tokens: int = 0
    cost_usd: float | None = None


class ChatResponse(BaseModel):
    answer: str
    tool_used: str | None
    data: dict | None = None
    presentation: str = "text"
    provider_used: str | None = None
    usage: ChatUsageResponse = ChatUsageResponse()
    usage_by_provider: dict[str, ChatUsageResponse] = {}


def _usage_response(usage) -> ChatUsageResponse:
    return ChatUsageResponse(
        prompt_tokens=usage.prompt_tokens,
        completion_tokens=usage.completion_tokens,
        total_tokens=usage.total_tokens,
        cost_usd=usage.cost_usd,
    )


@router.post(
    "",
    response_model=ChatResponse,
    summary="Ask a question in any language; answers use MCP reporting data only",
)
async def chat(
    payload: ChatRequest,
    service: Service = None,  # type: ignore[assignment]
) -> ChatResponse:
    assert service is not None
    question = payload.message.strip()
    if not question:
        raise HTTPException(status_code=422, detail="message must not be empty")
    try:
        result = await service.answer(
            question,
            as_of_date=payload.as_of_date,
            history=[ChatTurn(role=item.role, content=item.content) for item in payload.history],
            source=payload.source,
            provider=payload.provider,
        )
    except ChatNotConfiguredError as exc:
        raise HTTPException(status_code=503, detail="AI chat provider is not configured") from exc
    except ChatProviderError as exc:
        raise HTTPException(status_code=502, detail="AI chat service unavailable") from exc
    return ChatResponse(
        answer=result.answer,
        tool_used=result.tool_used,
        data=result.data,
        presentation=result.presentation,
        provider_used=result.provider_used,
        usage=_usage_response(result.usage),
        usage_by_provider={
            name: _usage_response(item) for name, item in result.usage_by_provider.items()
        },
    )
