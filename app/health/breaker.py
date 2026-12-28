"""The circuit breaker: closed, open, half open.

The decisions live here as pure functions of the stored state, so they can be
tested without Redis and explained without reading the storage layer. The store
only reads the state, calls these functions, and writes the result back in one
transaction.

Recovery is stated, not implied: while open, a provider gets no traffic until
the cooldown has passed. Then exactly circuit_half_open_max_calls probes are
allowed through as real requests. The breaker closes only after
circuit_half_open_successes successful probes in a row, and any failed probe
reopens it with a longer cooldown, so a provider that flaps gets quieter over
time instead of being hammered.
"""

from dataclasses import dataclass

from app.core.config import Settings

CLOSED = "closed"
OPEN = "open"
HALF_OPEN = "half_open"


@dataclass
class BreakerView:
    state: str = CLOSED
    opened_at_ms: int = 0
    probes: int = 0
    successes: int = 0
    cooldown_ms: int = 0


def read_view(raw: dict, settings: Settings) -> BreakerView:
    # Missing fields mean a provider nobody has seen fail yet.
    return BreakerView(
        state=raw.get("state") or CLOSED,
        opened_at_ms=int(raw.get("opened_at_ms") or 0),
        probes=int(raw.get("probes") or 0),
        successes=int(raw.get("successes") or 0),
        cooldown_ms=int(raw.get("cooldown_ms") or settings.circuit_recovery_timeout_seconds * 1000),
    )


def as_fields(view: BreakerView) -> dict:
    return {
        "state": view.state,
        "opened_at_ms": view.opened_at_ms,
        "probes": view.probes,
        "successes": view.successes,
        "cooldown_ms": view.cooldown_ms,
    }


def decide_acquire(view: BreakerView, now_ms: int, settings: Settings) -> tuple[bool, BreakerView | None]:
    """May this provider be called right now?

    Returns the decision and the state to write back, or None when nothing
    changes and the call can go ahead without touching Redis.
    """
    if view.state == CLOSED:
        return True, None

    if view.state == OPEN:
        waited_ms = now_ms - view.opened_at_ms
        if waited_ms < view.cooldown_ms:
            return False, None
        # The cooldown is over, so let this request be the probe.
        probe = BreakerView(
            state=HALF_OPEN,
            opened_at_ms=0,
            probes=1,
            successes=0,
            cooldown_ms=view.cooldown_ms,
        )
        return True, probe

    # Half open: a bounded number of probes, and no more.
    if view.probes >= settings.circuit_half_open_max_calls:
        return False, None

    more_probes = BreakerView(
        state=HALF_OPEN,
        opened_at_ms=0,
        probes=view.probes + 1,
        successes=view.successes,
        cooldown_ms=view.cooldown_ms,
    )
    return True, more_probes


def decide_record(
    view: BreakerView,
    ok: bool,
    trip_needed: bool,
    now_ms: int,
    settings: Settings,
) -> BreakerView | None:
    """Fold one finished call into the breaker state.

    trip_needed comes from the health window: it is the only thing allowed to
    open a closed breaker, so a single bad request cannot do it.
    """
    if view.state == CLOSED:
        if ok or not trip_needed:
            return None
        return BreakerView(state=OPEN, opened_at_ms=now_ms, probes=0, successes=0, cooldown_ms=view.cooldown_ms)

    if view.state == HALF_OPEN:
        if not ok:
            # One failed probe is enough to reopen, and the next wait is longer.
            doubled = min(view.cooldown_ms * 2, settings.circuit_max_cooldown_seconds * 1000)
            return BreakerView(state=OPEN, opened_at_ms=now_ms, probes=0, successes=0, cooldown_ms=doubled)

        successes = view.successes + 1
        if successes < settings.circuit_half_open_successes:
            # This probe is finished, so free the slot for the next one.
            return BreakerView(state=HALF_OPEN, opened_at_ms=0, probes=0, successes=successes, cooldown_ms=view.cooldown_ms)

        # Enough good probes in a row: the provider is back in the rotation.
        return BreakerView(state=CLOSED, opened_at_ms=0, probes=0, successes=0, cooldown_ms=settings.circuit_recovery_timeout_seconds * 1000)

    # Open, and a call finished anyway (a request already in flight). Leave the state alone.
    return None


def is_open(view: BreakerView) -> bool:
    return view.state == OPEN
