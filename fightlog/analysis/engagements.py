"""Split a log's PvP events into engagements (technical plan §4.4)."""

from itertools import groupby

from fightlog.parser import ActorKind, Event, Flag, ParsedLog

from .identity import actor_dict, actor_key, polarity
from .store import EventStore


def is_pvp(event: Event) -> bool:
    if event.flags & Flag.OBSERVED:
        return event.src.is_player and event.tgt.is_player
    other = event.tgt if event.src.kind == ActorKind.LISTENER else event.src
    return other.kind != ActorKind.LISTENER and other.is_player


def split_engagements(events: list[Event], gap_seconds: int, min_events: int) -> list[list[Event]]:
    pvp = [e for e in events if is_pvp(e)]
    groups: list[list[Event]] = []
    current: list[Event] = []
    for event in pvp:
        if current and event.t - current[-1].t > gap_seconds:
            groups.append(current)
            current = []
        current.append(event)
    if current:
        groups.append(current)
    return [g for g in groups if len(g) >= min_events]


def build_store(events: list[Event], log_id: int, listener_name: str | None) -> EventStore:
    store = EventStore()
    hulls: dict[tuple[str, str], list[int]] = {}
    for event in events:
        pol = polarity(event)
        src_key = actor_key(event.src, log_id, pol, listener_name)
        tgt_key = actor_key(event.tgt, log_id, pol, listener_name)
        for actor, key in ((event.src, src_key), (event.tgt, tgt_key)):
            if actor.kind == ActorKind.PILOT and actor.ship:
                span = hulls.setdefault((key, actor.ship), [event.t, event.t])
                span[1] = event.t
        store.append(
            t=event.t,
            kind=int(event.kind),
            src=store.actor_id(actor_dict(event.src, src_key, listener_name)),
            tgt=store.actor_id(actor_dict(event.tgt, tgt_key, listener_name)),
            module=store.module_id(event.module),
            amount=event.amount,
            quality=int(event.quality),
            flags=int(event.flags),
            line_no=event.line_no,
        )
    # Hull observations: (pilot key, ship, first seen, last seen) from labels in this log.
    store.meta["hulls"] = [[key, ship, span[0], span[1]] for (key, ship), span in sorted(hulls.items())]
    return store


def pilot_keys(store: EventStore) -> list[str]:
    """Keys of identified players in an engagement, used to cluster logs into fights."""
    return sorted({a["key"] for a in store.actors if a["key"].startswith("p:")})


def engagements_for_log(
    parsed: ParsedLog, log_id: int, gap_seconds: int, min_events: int, skip_ranges=(), known=(), seen_until=None
) -> list[EventStore]:
    """``skip_ranges``: [start, end] epoch pairs (inclusive) whose events are left out. What is next to them in the
    same stretch belongs to the same fight, so it only counts where the log still has an engagement (``known``, pairs
    like the others), or where it goes on after ``seen_until``, the last event before a longer copy came in."""

    def within(ranges, start: int, end: int) -> bool:
        return any(lo <= end and hi >= start for lo, hi in ranges)

    def counts(run: list[Event]) -> bool:
        new = seen_until is not None and run[-1].t > seen_until and len(run) >= min_events
        return new or within(known, run[0].t, run[-1].t)

    groups = []
    for group in split_engagements(parsed.events, gap_seconds, min_events):
        runs = [(skip, list(run)) for skip, run in groupby(group, key=lambda e: within(skip_ranges, e.t, e.t))]
        whole = len(runs) == 1
        groups += [run for skip, run in runs if not skip and (whole or counts(run))]
    return [build_store(group, log_id, parsed.listener) for group in groups]
