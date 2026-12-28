"""Which provider to try, in what order, for this request class.

A cheap classification call and a long generation should not fail over the same
way, so each class carries its own ordered preference list. That list is the
set the class may use: a provider that is enabled but not listed for the class
is not a fallback, it is simply not part of this class. Dropping it loudly is
better than a latency sensitive request quietly ending up on a provider the
class never chose.

The router only orders. It never overrides the breaker: a listed provider whose
breaker is open is skipped by the caller like any other open provider, and if
every provider in the list is open the request ends with a clean 503 that says
so.
"""

import logging

from app.core.config import Settings
from app.providers.models import Provider

logger = logging.getLogger(__name__)

DEFAULT_CLASS = "interactive"


def preference_for(request_class: str, settings: Settings) -> list[str]:
    preferences = settings.request_class_preferences
    return preferences.get(request_class) or preferences.get(DEFAULT_CLASS) or []


def order(providers: list[Provider], request_class: str, settings: Settings) -> list[Provider]:
    """The providers this class may use, in the order it prefers them.

    A provider that is enabled but not listed for the class keeps its configured
    place at the end. Silently dropping a provider because nobody added it to a
    list would be a worse failure than trying it last.
    """
    wanted = preference_for(request_class, settings)
    by_name = {provider.name: provider for provider in providers}

    ordered = []
    for name in wanted:
        provider = by_name.get(name)
        if provider is not None:
            ordered.append(provider)

    for provider in providers:
        if provider.name not in wanted:
            logger.warning(f"provider_not_in_class_list provider={provider.name} request_class={request_class}")

    return ordered
