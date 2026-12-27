"""Split a log's PvP events into engagements (technical plan §4.4)."""

from bisect import bisect_left, bisect_right
from itertools import groupby

from fightlog.parser import ActorKind, Event, Flag, Kind, ParsedLog

from .identity import actor_dict, actor_key, polarity
from .store import EventStore


def is_pvp(event: Event) -> bool:
    if event.flags & Flag.OBSERVED:
        return event.src.is_player and event.tgt.is_player
    other = event.tgt if event.src.kind == ActorKind.LISTENER else event.src
    return other.kind != ActorKind.LISTENER and other.is_player


def is_open_miss(event: Event) -> bool:
    """A miss names the other end with a bare name only, which this log alone can't always place.

    It is kept until the fight's other logs can tell (``name_misses``), but proves nothing: it is no PvP event.
    """
    return event.kind == Kind.MISS and any(a.kind == ActorKind.UNKNOWN and a.name for a in (event.src, event.tgt))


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


def cut_store(store: EventStore, at: int) -> tuple[EventStore, EventStore]:
    """An engagement in two: before ``at``, and from then on. Each part only knows its own pilots and hulls.

    Each still starts and ends with a PvP event, so open misses around ``at`` are dropped.
    """
    times = store.column("t")
    idx = bisect_left(times, at)
    halves = trim(store.slice(0, idx)), trim(store.slice(idx, len(times)))
    parts = tuple(half.pick(range(len(half))) for half in halves)
    for part in filter(len, parts):
        keys = {actor["key"] for actor in part.actors}
        start, end = part.column("t")[0], part.column("t")[-1]
        part.meta["hulls"] = [
            [key, ship, max(first, start), min(last, end)]
            for key, ship, first, last in store.meta.get("hulls", [])
            if key in keys and first <= end and last >= start
        ]
    return parts


def pvp_rows(store: EventStore) -> list[int]:
    """The rows of an engagement store that are PvP events. The others are open misses, with an UNKNOWN end."""
    is_open = [actor.get("kind") == ActorKind.UNKNOWN for actor in store.actors]
    ends = zip(store.column("src"), store.column("tgt"))
    return [i for i, (src, tgt) in enumerate(ends) if not (is_open[src] or is_open[tgt])]


def _ends(store: EventStore, rows) -> set[int]:
    """The actors in these rows, as indexes."""
    return {column[i] for column in (store.column("src"), store.column("tgt")) for i in rows}


def pilot_keys(store: EventStore) -> list[str]:
    """Keys of identified players in an engagement's PvP events, used to cluster logs into fights."""
    keys = {store.actors[i]["key"] for i in _ends(store, pvp_rows(store))}
    return sorted(key for key in keys if key.startswith("p:"))


def trim(store: EventStore) -> EventStore:
    """Part of an engagement store, without the open misses before and after its PvP events."""
    rows = pvp_rows(store)
    if not rows:
        return store.slice(0, 0)
    times = store.column("t")
    return store.slice(bisect_left(times, times[rows[0]]), bisect_right(times, times[rows[-1]]))


def name_misses(stores: list[EventStore]) -> list[EventStore]:
    """The engagement stores of one fight, with each open miss given to the pilot it names, or else taken out.

    A bare name is the pilot of exactly that name, if any log of the fight has one (technical plan §4.3, rule 2).
    Otherwise it could be an NPC newer than the catalog, so it must not show up anywhere.
    """
    # Half of a fight that was split still lists the actors of the other half: only those in a row count.
    pilots = {store.actors[i]["key"] for store in stores for i in _ends(store, range(len(store)))}
    return [_name_misses(store, pilots) for store in stores]


def _name_misses(store: EventStore, pilots: set[str]) -> EventStore:
    if not any(actor.get("kind") == ActorKind.UNKNOWN for actor in store.actors):
        return store
    named = store.slice(0, len(store))
    for i, actor in enumerate(named.actors):
        key = f"p:{actor.get('name')}"
        if actor.get("kind") == ActorKind.UNKNOWN and key in pilots:
            named.actors[i] = {"key": key, "kind": ActorKind.PILOT, "name": actor["name"]}
    rows = pvp_rows(named)
    # The listener goes too if the misses taken out are all they did.
    gone = _ends(named, range(len(named))) - _ends(named, rows)
    gone |= {i for i, actor in enumerate(named.actors) if actor.get("kind") == ActorKind.UNKNOWN}
    stay = [i for i in range(len(named.actors)) if i not in gone]
    index = {old: new for new, old in enumerate(stay)}
    out = EventStore(named.columns, [named.actors[i] for i in stay], named.modules, named.meta)
    for name in named.names:
        values = [named.data[name][i] for i in rows]
        out.data[name].extend([index[v] for v in values] if name in ("src", "tgt") else values)
    return out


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
    open_misses = [e for e in parsed.events if is_open_miss(e) and not within(skip_ranges, e.t, e.t)]
    for group in groups:
        # Those in between come along, and change nothing about where an engagement starts and ends.
        group += [e for e in open_misses if group[0].t <= e.t <= group[-1].t]
        group.sort(key=lambda e: (e.t, e.line_no))
    return [build_store(group, log_id, parsed.listener) for group in groups]
