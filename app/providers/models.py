from pydantic import BaseModel, SecretStr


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
    finish_reason: str | None = None   
    prompt_tokens: int = 0
    completion_tokens: int = 0
    latency_ms: float = 0.0        

# The instruction a continuation carries. It lives here because both the
# streaming service (which writes it) and the mock (which has to obey it, so a
# test can see a clean continuation) need the same string.
CONTINUE_PROMPT = (
    "Continue the answer from exactly where it stopped. Do not repeat any word "
    "that is already written."
)
