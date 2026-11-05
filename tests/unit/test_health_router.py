from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.routers import health


def make_client():
    app = FastAPI()
    app.include_router(health.router)
    return TestClient(app)


def test_api_key():
    response = make_client().get("/health")
    assert response.status_code == 200
    assert response.json() == {"status": "ok"}


def test_provider_is_enabled(monkeypatch):
    monkeypatch.setattr(health, "get_enabled_providers", lambda: ["a", "b"])
    response = make_client().get("/health/ready")
    assert response.status_code == 200
    assert response.json()["enabled_providers"] == 2


def test_without_providers(monkeypatch):
    monkeypatch.setattr(health, "get_enabled_providers", lambda: [])
    response = make_client().get("/health/ready")
    assert response.status_code == 503
    assert response.json()["status"] == "not_ready"


def test_provider_names(monkeypatch):
    monkeypatch.setattr(health, "get_enabled_providers", lambda: ["secret-name"])
    assert "secret-name" not in make_client().get("/health/ready").text