from pydantic import BaseModel, Field, SecretStr


class Provider(BaseModel):
    # Settings of one provider. They never change while the app runs.
    # Live state (breaker, health) is stored in Redis
    name: str
    model: str
    api_key: SecretStr
    timeout_seconds: float
    enabled: bool = True


class CallResult(BaseModel):
    provider: str
    model: str
    content: str
    # A turn that calls a tool instead of answering: one complete call per entry.
    tool_calls: list[dict] | None = None
    finish_reason: str | None = None
    prompt_tokens: int = 0
    completion_tokens: int = 0
    latency_ms: float = 0.0


class StreamDelta(BaseModel):
    """One piece of a streamed answer.

    Text is the common case. An agent turn also streams tool calls, as JSON
    argument fragments that only mean something once the whole call has arrived,
    and the last chunk may carry the provider's own token counts.
    """
    content: str = ""
    tool_calls: list[dict] = Field(default_factory=list)
    usage: dict | None = None
    finish_reason: str | None = None


# The instruction a continuation carries. It lives here because both the
# streaming service (which writes it) and the mock (which has to obey it, so a
# test can see a clean continuation) need the same string.
CONTINUE_PROMPT = (
    "Continue the answer from exactly where it stopped. Do not repeat any word "
    "that is already written."
)
