"""Run the gateway with two mock providers, so a chaos run needs no API keys.

    ENABLE_CHAOS=true ENABLE_MOCK_PROVIDER=true \\
        uvicorn demo_app:app --app-dir scripts --port 8000

Then, in another terminal:

    python scripts/chaos_run.py --tenant-key <from add_tenant> --admin-key <GATEWAY_API_KEY>

Two providers, both on the mock, named after the two real ones so the class
lists and the fallback order behave exactly as they do in production. Break one
with /chaos/inject and the run measures the same path a real outage takes.
"""

from pydantic import SecretStr

from app.main import app  # noqa: F401
from app.providers.models import Provider
from app.services import gateway_service

DEMO_PROVIDERS = [
    Provider(name="gemini", model="mock/gemini", api_key=SecretStr("mock"), timeout_seconds=5),
    Provider(name="openrouter", model="mock/openrouter", api_key=SecretStr("mock"), timeout_seconds=5),
]


def demo_providers():
    return list(DEMO_PROVIDERS)


gateway_service.get_enabled_providers = demo_providers
