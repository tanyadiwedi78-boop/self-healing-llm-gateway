import pytest

from app.core.config import get_settings
from app.providers import registry


@pytest.fixture(autouse=True)
def clear_caches():
    """Settings and the provider list are cached, so clear both around every test."""
    get_settings.cache_clear()
    registry.get_providers.cache_clear()
    yield
    get_settings.cache_clear()
    registry.get_providers.cache_clear()


def configure(monkeypatch, **env):
    for key, value in env.items():
        monkeypatch.setenv(key, value)
    get_settings.cache_clear()
    registry.get_providers.cache_clear()


def test_each_provider_keeps_its_own_name(monkeypatch):
    # Health windows, breaker keys and cost attribution are keyed by this name.
    # Two providers sharing one name would make one provider's failure look like
    # the other's.
    configure(
        monkeypatch,
        GEMINI_API_KEY="gemini-key",
        OPENROUTER_API_KEY="openrouter-key",
        OPENAI_API_KEY="openai-key",
    )
    names = [provider.name for provider in registry.get_providers()]
    assert names == ["gemini", "openrouter", "openai"]


def test_the_unfunded_provider_is_last(monkeypatch):
    # OpenAI has no credit, so it must never be reached before a free provider.
    configure(
        monkeypatch,
        GEMINI_API_KEY="gemini-key",
        OPENROUTER_API_KEY="openrouter-key",
        OPENAI_API_KEY="openai-key",
    )
    names = [provider.name for provider in registry.get_providers()]
    assert names[-1] == "openai"


def test_mock_provider_is_added_once(monkeypatch):
    configure(
        monkeypatch,
        GEMINI_API_KEY="gemini-key",
        OPENROUTER_API_KEY="openrouter-key",
        ENABLE_MOCK_PROVIDER="true",
    )
    names = [provider.name for provider in registry.get_providers()]
    assert names == ["gemini", "openrouter", "mock"]


def test_provider_without_a_key_is_left_out(monkeypatch):
    configure(monkeypatch, GEMINI_API_KEY="", OPENROUTER_API_KEY="openrouter-key")
    assert [provider.name for provider in registry.get_providers()] == ["openrouter"]


def test_provider_without_a_model_is_left_out(monkeypatch):
    configure(
        monkeypatch,
        GEMINI_API_KEY="gemini-key",
        OPENROUTER_API_KEY="openrouter-key",
        OPENROUTER_MODEL="",
    )
    assert [provider.name for provider in registry.get_providers()] == ["gemini"]


def test_disabled_list_is_empty_without_keys(monkeypatch):
    configure(monkeypatch, GEMINI_API_KEY="", OPENROUTER_API_KEY="", OPENAI_API_KEY="")
    assert registry.get_enabled_providers() == []
    with pytest.raises(RuntimeError):
        registry.check_providers_ready()
