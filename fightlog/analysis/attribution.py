"""Who was "Unknown Loki"? (technical plan §5.2, ship-type-only actors).

Per event, dedupe already named every row that another log could tell about. This module
decides about the rows of a label that nobody else could name, in order:
1. elimination: exactly one pilot on the implied side flew that hull, and no logged
   pilot who could have sent it shows the matching event in their own log
2. otherwise the actor stays unattributed
A curator's choice for the label wins over both.
"""

from dataclasses import dataclass

from .hulls import HullTimeline
from .identity import FRIENDLY_ACT, HOSTILE_ACT


@dataclass
class ShipOnlyActor:
    key: str  # s:<log>:<polarity>:<label>
    log_id: int
    polarity: str
    ship: str
    times: list[int]
    listener_key: str  # the log's listener, who the actor interacted with
    tickers: frozenset = frozenset()  # corporation and alliance, if the label shows them


def parse_ship_only_key(key: str) -> tuple[int, str, str] | None:
    if not key.startswith("s:"):
        return None
    try:
        _, log_id, pol, label = key.split(":", 3)
        return int(log_id), pol, label
    except ValueError:
        return None


def attribute(
    actors: list[ShipOnlyActor],
    side_of: dict[str, int | None],
    pilots: set[str],
    hulls: HullTimeline,
    log_windows: dict[str, list[tuple[int, int]]],
    overrides: dict[str, str] | None = None,
    tickers: dict[str, set[str]] | None = None,
) -> dict[str, tuple[str, str]]:
    """Map ship-only key → (pilot key, source). ``log_windows``: what the log of each session of a listener covers."""
    overrides = overrides or {}
    result: dict[str, tuple[str, str]] = {}
    for actor in actors:
        if actor.key in overrides:
            result[actor.key] = (overrides[actor.key], "manual")
            continue
        listener_side = side_of.get(actor.listener_key)
        if listener_side is None or actor.polarity not in (FRIENDLY_ACT, HOSTILE_ACT):
            continue
        candidates = []
        for pilot in pilots:
            if pilot == actor.listener_key:
                continue
            side = side_of.get(pilot)
            if side is None:
                continue
            flown_for = (tickers or {}).get(pilot)
            if actor.tickers and flown_for and actor.tickers.isdisjoint(flown_for):
                continue
            if actor.polarity == FRIENDLY_ACT and side != listener_side:
                continue
            if actor.polarity == HOSTILE_ACT and side == listener_side:
                continue
            unnamed = pilot in log_windows and not hulls.known(pilot)  # a listener's own log doesn't tell their hull
            if not unnamed and not hulls.flew(pilot, actor.ship):
                continue
            if not all(hulls.compatible(pilot, actor.ship, t) for t in actor.times[:: max(1, len(actor.times) // 20)]):
                continue
            windows = log_windows.get(pilot, ())
            covered = [any(first <= t <= last for first, last in windows) for t in actor.times]
            if all(covered):
                # This pilot uploaded a log covering the events; had they sent them,
                # dedupe would have matched them against their own log.
                continue
            # With a log of only part of the events, or an unknown hull, they could be one of several senders.
            candidates.append((pilot, not unnamed and not any(covered)))
        if len(candidates) == 1 and candidates[0][1]:
            result[actor.key] = (candidates[0][0], "elimination")
    return result
