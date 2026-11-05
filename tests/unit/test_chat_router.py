from fastapi import FastAPI
from fastapi.responses import JSONResponse
from fastapi.testclient import TestClient
from pydantic import SecretStr

from app.core.auth import TenantContext, get_tenant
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


def test_streaming_is_refused():
    body = {"messages": [{"role": "user", "content": "hi"}], "stream": True}
    response = make_client().post("/v1/chat/completions", json=body, headers=GOOD_HEADERS)
    assert response.status_code == 400
    assert response.json()["error"]["type"] == "invalid_request"