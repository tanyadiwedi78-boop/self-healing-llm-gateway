from pydantic import BaseModel, Field


class ChatMessageResponse(BaseModel):
    role: str = "assistant"
    content: str | None = None
    # An agent turn: the tool calls the model asked for instead of an answer.
    tool_calls: list[dict] | None = None


class ChoiceResponse(BaseModel):
    index: int = 0
    message: ChatMessageResponse
    finish_reason: str | None = None


class UsageResponse(BaseModel):
    
    prompt_tokens: int = 0
    completion_tokens: int = 0
    total_tokens: int = 0


class GatewayMetadata(BaseModel):
    # Extra info added by our gateway
    provider: str                  
    request_id: str
    latency_ms: float              
    cost_usd: float = 0.0          
    fallback_used: bool = False    
    attempts: list[str] = Field(default_factory=list)   # failed tries, e.g. ["openrouter:rate_limit"]
    cached: bool = False          
    # Hedging: who else was asked, and what the losing call cost.
    hedged: bool = False
    hedge_losers: list[str] = Field(default_factory=list)   # e.g. ["openrouter:cancelled"]
    hedge_extra_tokens: int = 0
    hedge_extra_cost_usd: float = 0.0
    hedge_waste_known: bool = True


class ChatCompletionResponse(BaseModel):
    # OpenAI-style response 
    id: str
    object: str = "chat.completion"
    created: int                   
    model: str                     
    choices: list[ChoiceResponse]
    usage: UsageResponse
    gateway_metadata: GatewayMetadata