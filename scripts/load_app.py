"""The app a load run starts: two healthy mock providers.

Both answer quickly, so the only thing the run measures is what the gateway does
when one of them is taken away. The load is synthetic and the README says so.

    uvicorn load_app:app --app-dir scripts --port 8000
"""

from app.providers import mock

mock.set_behavior("gemini", latency_ms=20, report_usage=True)
mock.set_behavior("openrouter", latency_ms=25, report_usage=True)

from app.main import app  # noqa: E402,F401
