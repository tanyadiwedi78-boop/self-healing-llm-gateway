import pytest
from pydantic import SecretStr

from app.core.config import Settings
from app.providers.models import Provider
from app.routing import router


def provider(name):
    return Provider(name=name, model=f"mock/{name}", api_key=SecretStr("x"), timeout_seconds=5)


def settings(preferences=None):
    base = Settings()
    if preferences is not None:
        base.request_class_preferences = preferences
    return base


def names(providers):
    return [p.name for p in providers]


def test_each_class_gets_its_own_order():
    config = settings(
        {
            "interactive": ["fast", "cheap"],
            "deferrable": ["cheap", "fast"],
        }
    )
    providers = [provider("fast"), provider("cheap")]

    interactive = router.order(providers, "interactive", config)
    deferrable = router.order(providers, "deferrable", config)

    assert names(interactive) == ["fast", "cheap"]
    assert names(deferrable) == ["cheap", "fast"]


def test_a_provider_missing_for_this_class_is_not_used():
    config = settings({"interactive": ["fast"], "deferrable": ["cheap"]})
    providers = [provider("fast"), provider("cheap")]

    ordered = router.order(providers, "deferrable", config)

    assert names(ordered) == ["cheap"]


def test_an_unlisted_provider_is_not_part_of_the_class():
    # The list is the set. A provider nobody added to the class is not a
    # fallback for it, however healthy it is.
    config = settings({"interactive": ["fast", "cheap"]})
    providers = [provider("fast"), provider("cheap"), provider("newcomer")]

    ordered = router.order(providers, "interactive", config)

    assert names(ordered) == ["fast", "cheap"]


def test_an_unknown_class_falls_back_to_the_default_list():
    config = settings({"interactive": ["fast", "cheap"]})
    providers = [provider("cheap"), provider("fast")]

    ordered = router.order(providers, "something-new", config)

    assert names(ordered) == ["fast", "cheap"]


def test_a_provider_that_is_disabled_never_appears():
    config = settings({"interactive": ["fast", "cheap"]})
    providers = [provider("fast")]

    ordered = router.order(providers, "interactive", config)

    assert names(ordered) == ["fast"]
