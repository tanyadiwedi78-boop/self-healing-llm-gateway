class GatewayError(Exception):
    """Base class for every error this gateway raises on purpose.

    http_status  what the caller gets
    error_type   machine readable name, appears in the body and in logs
    retryable    the same request could succeed later (rate limit, timeout)
    counts_against_provider  the provider was at fault, so its health suffers.
                 A bad request from a caller must never make a provider look
                 unhealthy, which is why this is a separate flag.
    """

    http_status: int = 500
    error_type: str = "gateway_error"
    retryable: bool = False
    counts_against_provider: bool = False

    def __init__(self, message: str = "", *, provider: str | None = None):
        super().__init__(message)
        self.message = message
        self.provider = provider

    def to_dict(self) -> dict:
        """OpenAI style error body so existing clients can parse it."""
        return {
            "error": {
                "message": self.message,
                "type": self.error_type,
                "provider": self.provider,
                "retryable": self.retryable,
            }
        }


# ---------- Errors coming from a provider ----------

class ProviderError(GatewayError):
    """Base class: a provider call failed."""
    http_status = 502
    error_type = "provider_error"
    retryable = True
    counts_against_provider = True


class RateLimitError(ProviderError):
    http_status = 429
    error_type = "rate_limit"


class ProviderTimeoutError(ProviderError):
    http_status = 504
    error_type = "timeout"


class ProviderServerError(ProviderError):
    """Provider returned a 5xx response."""
    error_type = "server_error"


class ProviderConnectionError(ProviderError):
    """Network level failure: the provider could not be reached."""
    error_type = "connection_error"


class ProviderAuthError(ProviderError):
    """The provider API key is invalid or expired. This is our configuration
    problem, so retrying is pointless, but the provider must be marked unhealthy."""
    error_type = "provider_auth"
    retryable = False


class ProviderModelNotFoundError(ProviderError):
    """Model name is wrong or retired (HTTP 404)."""
    error_type = "model_not_found"
    retryable = False


class UnfundedProviderError(ProviderError):
    """The provider account cannot be billed: no credit, or a hard quota.

    This is our billing fact, not the provider's health, so it does not count
    against the provider. It is also never retried: a retry on an unfunded
    account costs a request and cannot succeed.
    """
    retryable = False
    counts_against_provider = False
    unfunded = True


class ProviderQuotaError(UnfundedProviderError):
    """No credits left: a billing problem, not a short rate limit."""
    error_type = "quota_exceeded"


class PaymentRequiredError(UnfundedProviderError):
    """The provider answered 402 Payment Required."""
    http_status = 402
    error_type = "payment_required"


class ContentFilterError(ProviderError):
    """The provider blocked the content. The provider itself is healthy,
    so this does not count against its health."""
    http_status = 400
    error_type = "content_filter"
    retryable = False
    counts_against_provider = False
    public_message = "The request was blocked by the model provider's content policy."


class BadRequestError(ProviderError):
    """The request itself was invalid (the caller's mistake), not the provider's."""
    http_status = 400
    error_type = "bad_request"
    retryable = False
    counts_against_provider = False
    public_message = "The model provider rejected the request."


# ---------- Gateway level errors ----------

class CircuitOpenError(GatewayError):
    """The breaker is open, so the provider was not called at all.
    It does not count against health because no call was made."""
    http_status = 503
    error_type = "circuit_open"
    retryable = True


class DeadlineExceededError(GatewayError):
    """The request ran out of its own deadline before a provider answered.

    The caller set that deadline, so retrying the same request would only
    spend the same time again.
    """
    http_status = 504
    error_type = "deadline_exceeded"
    retryable = False

    def __init__(self, message: str = "", *, attempts: list[str] | None = None, provider=None):
        super().__init__(message, provider=provider)
        self.attempts = attempts or []

    def to_dict(self) -> dict:
        body = super().to_dict()
        body["error"]["attempts"] = self.attempts
        return body


class AllProvidersFailedError(GatewayError):
    """Every provider in the fallback chain failed."""
    http_status = 503
    error_type = "all_providers_failed"

    def __init__(self, message: str = "", *, attempts: list[str] | None = None):
        super().__init__(message)
        self.attempts = attempts or []   # e.g. ["openrouter:rate_limit", "gemini:timeout"]


class MissingMetadataError(GatewayError):
    """Tenant, feature, or request id is missing."""
    http_status = 400
    error_type = "missing_metadata"


class InvalidMetadataError(GatewayError):
    http_status = 400
    error_type = "invalid_metadata"


class UnauthorizedError(GatewayError):
    """The client's gateway API key is invalid."""
    http_status = 401
    error_type = "unauthorized"


class ForbiddenError(GatewayError):
    """Logged in, but not allowed to do this."""
    http_status = 403
    error_type = "forbidden"


class IdempotencyConflictError(GatewayError):
    """The same key is already in flight. The first request has not finished."""
    http_status = 409
    error_type = "idempotency_in_flight"
    retryable = True


class IdempotencyKeyReusedError(GatewayError):
    """The same key arrived with a different body. That is a client bug, not a replay."""
    http_status = 422
    error_type = "idempotency_key_reused"
    retryable = False


class QueueFullError(GatewayError):
    """Deferrable work arrived while the queue was at its limit."""
    http_status = 503
    error_type = "queue_full"
    retryable = True


class BudgetExceededError(GatewayError):
    """The tenant has used its budget for this period. Nothing was spent here."""
    http_status = 429
    error_type = "budget_exceeded"
    retryable = False


class NotFoundError(GatewayError):
    http_status = 404
    error_type = "not_found"


class RequestTooLargeError(GatewayError):
    http_status = 413
    error_type = "request_too_large"


class InvalidRequestError(GatewayError):
    http_status = 400
    error_type = "invalid_request"
