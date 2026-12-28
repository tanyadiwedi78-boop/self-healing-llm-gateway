from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field


class ToolFunction(BaseModel):
    """The callable a model may choose to invoke."""
    name: str
    description: str | None = None
    parameters: dict[str, Any] = Field(default_factory=dict)


class Tool(BaseModel):
    type: Literal["function"] = "function"
    function: ToolFunction


class ToolCallFunction(BaseModel):
    # Arguments arrive as a JSON string, and a streamed call sends it in pieces.
    name: str | None = None
    arguments: str | None = None


class ToolCall(BaseModel):
    id: str | None = None
    type: Literal["function"] = "function"
    index: int | None = None
    function: ToolCallFunction = Field(default_factory=ToolCallFunction)


class Message(BaseModel):
    """One message in the conversation.

    An agent's turn is not only text. An assistant message may carry tool calls,
    and a tool message carries the result of one, addressed by tool_call_id.
    """
    role: Literal["system", "user", "assistant", "tool"]
    content: str | None = None
    name: str | None = None
    tool_calls: list[ToolCall] | None = None
    tool_call_id: str | None = None


class ChatRequest(BaseModel):
    """The body of POST /v1/chat/completions."""

    model_config = ConfigDict(extra="ignore")

    model: str | None = None

    messages: list[Message] = Field(min_length=1)

    # Agent traffic: the tools the model may call, and whether it must call one.
    tools: list[Tool] | None = None
    tool_choice: str | dict[str, Any] | None = None

    # Optional limits. Pydantic rejects bad values automatically.
    max_tokens: int | None = Field(default=None, gt=0)
    temperature: float | None = Field(default=None, ge=0, le=2)

    stream: bool = False
