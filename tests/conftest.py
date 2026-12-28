import pytest

from app.core.auth import load_tenants
from app.core.config import get_settings


@pytest.fixture(autouse=True)
def clean_global_caches():
    """Settings and the tenant file are cached for the life of a process.

    Every test sets its own environment and its own tenants file, so both
    caches are cleared around each test. Without this a later test silently
    authenticates against the tenants file an earlier test created.
    """
    get_settings.cache_clear()
    load_tenants.cache_clear()
    yield
    get_settings.cache_clear()
    load_tenants.cache_clear()
