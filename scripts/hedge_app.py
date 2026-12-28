"""The app a hedging run starts: two mock providers with a tail.

Both providers answer, and both are slow in a way a fixed latency cannot show.
gemini is usually fast and sometimes very slow; openrouter is steady. That is
the shape hedging is for, and it is injected here rather than pretended.

    uvicorn hedge_app:app --app-dir scripts --port 8000
"""

from app.providers import mock

# Usually 80 ms, sometimes up to 400 ms.
mock.set_behavior("gemini", latency_ms=80, jitter_ms=320, report_usage=True)
# Steady at 120 ms, with a small spread.
mock.set_behavior("openrouter", latency_ms=120, jitter_ms=40, report_usage=True)

from app.main import app  # noqa: E402,F401
