import pytest
from fastapi import FastAPI
from fastapi.responses import JSONResponse
from fastapi.testclient import TestClient
from pydantic import SecretStr

from app.core.auth import TenantContext, get_tenant
from app.core.config import get_settings
from app.core.exceptions import GatewayError
from app.middleware.request_id import RequestIdMiddleware
from app.providers import mock
from app.providers.models import Provider
from app.routers import chat
from app.services import gateway_service

GOOD_BODY = {"messages": [{"role": "user", "content": "hello"}]}
GOOD_HEADERS = {"X-Feature": "test"}


def make_provider(name):
    return Provider(name=name, model=f"mock/{name}", api_key=SecretStr("x"), timeout_seconds=5)


def fake_tenant():
    return TenantContext(tenant_id="tenant-a")


def make_client(logged_in=True):
    app = FastAPI()
    app.add_middleware(RequestIdMiddleware)

    @app.exception_handler(GatewayError)
    async def handle_error(request, error):
        return JSONResponse(status_code=error.http_status, content=error.to_dict())

    app.include_router(chat.router)

    if logged_in:
        app.dependency_overrides[get_tenant] = fake_tenant
    return TestClient(app)


def use_providers(monkeypatch, names):
    providers = [make_provider(name) for name in names]

    def fake_get_enabled_providers():
        return providers

    monkeypatch.setattr(gateway_service, "get_enabled_providers", fake_get_enabled_providers)


@pytest.fixture(autouse=True)
def no_retries(monkeypatch):
    # These tests are about fallback order, not about retries. Retries have
    # their own test file, so keep every provider to one attempt here.
    monkeypatch.setenv("MAX_RETRIES", "0")
    # The class list is the set a class may use, so name these providers in it.
    monkeypatch.setenv("REQUEST_CLASS_PREFERENCES", '{"interactive": ["a", "b"], "deferrable": ["a", "b"]}')
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


def setup_function():
    mock.reset_behaviors()


def test_good_request(monkeypatch):
    use_providers(monkeypatch, ["a", "b"])
    response = make_client().post("/v1/chat/completions", json=GOOD_BODY, headers=GOOD_HEADERS)
    data = response.json()
    assert response.status_code == 200
    assert data["choices"][0]["message"]["content"] == "mock answer from a"
    assert data["gateway_metadata"]["provider"] == "a"
    assert response.headers["X-Gateway-Provider"] == "a"
    # There is no cache, so no answer may claim to have come from one.
    assert "cached" not in data["gateway_metadata"]


def test_fallback_is_visible(monkeypatch):
    use_providers(monkeypatch, ["a", "b"])
    mock.set_behavior("a", error="server_error")
    response = make_client().post("/v1/chat/completions", json=GOOD_BODY, headers=GOOD_HEADERS)
    info = response.json()["gateway_metadata"]
    assert info["provider"] == "b"
    assert info["fallback_used"] is True
    assert info["attempts"] == ["a:server_error"]


def test_all_providers_down_gives_clean_503(monkeypatch):
    use_providers(monkeypatch, ["a", "b"])
    mock.set_behavior("a", error="rate_limit")
    mock.set_behavior("b", error="timeout")
    response = make_client().post("/v1/chat/completions", json=GOOD_BODY, headers=GOOD_HEADERS)
    assert response.status_code == 503
    assert response.json()["error"]["type"] == "all_providers_failed"


def test_missing_feature_header():
    response = make_client().post("/v1/chat/completions", json=GOOD_BODY)
    assert response.status_code == 400
    assert response.json()["error"]["type"] == "missing_metadata"


def test_no_api_key_gives_401():
    client = make_client(logged_in=False)
    response = client.post("/v1/chat/completions", json=GOOD_BODY, headers=GOOD_HEADERS)
    assert response.status_code == 401


def test_too_many_messages():
    body = {"messages": [{"role": "user", "content": "hi"}] * 51}
    response = make_client().post("/v1/chat/completions", json=body, headers=GOOD_HEADERS)
    assert response.status_code == 413
    assert response.json()["error"]["type"] == "request_too_large"


def test_too_many_characters():
    body = {"messages": [{"role": "user", "content": "x" * 60_000}]}
    response = make_client().post("/v1/chat/completions", json=body, headers=GOOD_HEADERS)
    assert response.status_code == 413


def test_streaming_is_answered_as_events():
    # The streaming path itself has its own file; this only checks the router
    # sends it there instead of refusing it.
    body = {"messages": [{"role": "user", "content": "hi"}], "stream": True}
    response = make_client().post("/v1/chat/completions", json=body, headers=GOOD_HEADERS)
    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/event-stream")

def test_an_unfunded_provider_is_skipped_and_the_chain_continues(monkeypatch):
    # OpenAI has no credit. That is a billing fact, not the provider's health,
    # and it must not end the request while another provider can answer.
    monkeypatch.setenv("REQUEST_CLASS_PREFERENCES", '{"interactive": ["openai", "b"], "deferrable": ["openai", "b"]}')
    get_settings.cache_clear()
    use_providers(monkeypatch, ["openai", "b"])
    mock.set_behavior("openai", error="quota_exceeded")
    response = make_client().post("/v1/chat/completions", json=GOOD_BODY, headers=GOOD_HEADERS)

    assert response.status_code == 200
    info = response.json()["gateway_metadata"]
    assert info["provider"] == "b"
    assert info["attempts"] == ["openai:quota_exceeded"]


def test_a_402_is_classified_as_unfunded():
    from app.core import exceptions as errors
    from app.providers.litellm_client import convert_error

    class FakePaymentRequired(Exception):
        status_code = 402

    error = convert_error(FakePaymentRequired("no credit"), "openai")

    assert isinstance(error, errors.PaymentRequiredError)
    assert error.retryable is False
    assert error.counts_against_provider is False
    assert error.unfunded is True


def test_a_caller_fault_error_does_not_try_the_next_provider(monkeypatch):
    use_providers(monkeypatch, ["a", "b"])
    mock.set_behavior("a", error="content_filter")
    response = make_client().post("/v1/chat/completions", json=GOOD_BODY, headers=GOOD_HEADERS)

    assert response.status_code == 400
    assert response.json()["error"]["type"] == "content_filter"
