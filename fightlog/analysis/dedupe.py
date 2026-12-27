"""Cross-log duplicate grouping (technical plan §5.3).

When both ends of an interaction uploaded a log, the event appears twice: A's "to B"
and B's "from A". Tackle also appears in the log of everybody who saw it. Matched copies
share a ``dup_group``; aggregation counts a group once if any of its logs is active.

Matching also names ship-type-only ends ("boosted by Loki"): one label can stand for
several pilots, so each event takes its names from its own copies. Every copy gets
them, so the event reads the same whichever logs are active.
"""

from bisect import bisect_left
from collections import defaultdict, deque

from fightlog.parser import ActorKind, Flag, Kind
from fightlog.parser.events import FRIENDLY_KINDS

from .hulls import HullTimeline

TACKLE = (int(Kind.SCRAM), int(Kind.DISRUPT))
MAX_SWAPS = 50  # how far _pair_up looks to free an event; keeps long runs of tackle linear


class _Pool:
    """Unmatched candidate rows by signature, sorted by time."""

    def __init__(self):
        self.times: dict = defaultdict(list)
        self.rows: dict = defaultdict(list)
        self.used: set = set()

    def add(self, sig, t: int, row: int) -> None:
        self.times[sig].append(t)
        self.rows[sig].append(row)

    def finish(self) -> None:
        for sig, times in self.times.items():
            order = sorted(range(len(times)), key=times.__getitem__)
            self.times[sig] = [times[i] for i in order]
            self.rows[sig] = [self.rows[sig][i] for i in order]

    def take(self, sigs, t: int, tolerance: int, accept) -> int | None:
        """The row closest to t under any of these signatures. Of equally close ones, the first signature's."""
        best, best_gap = None, None
        for sig in sigs:
            times = self.times.get(sig, ())
            i = bisect_left(times, t - tolerance)
            while i < len(times) and times[i] <= t + tolerance:
                row, gap = self.rows[sig][i], abs(times[i] - t)
                if (best is None or gap < best_gap) and row not in self.used and accept(row):
                    best, best_gap = row, gap
                i += 1
        if best is not None:
            self.used.add(best)
        return best


class _Tackle:
    """One tackle attempt, with the rows that show it: at most one per listener.

    An end is (key, ship); either is None while no copy tells.
    """

    __slots__ = ("t", "src", "tgt", "rows", "listeners", "onlookers")

    def __init__(self, t: int):
        self.t = t
        self.src = self.tgt = (None, None)
        self.rows: list[int] = []
        self.listeners: set[str] = set()
        self.onlookers: set[str] = set()  # listeners who saw it happen to others, so they are neither end

    def fits(self, src: tuple, tgt: tuple, onlooker: str | None, friends: set[frozenset]) -> bool:
        """Whether a row with these ends can show this attempt. ``onlooker``: the listener, if they are neither end."""
        if {src[0], tgt[0]} & self.onlookers or (onlooker and onlooker in (self.src[0], self.tgt[0])):
            return False
        if not (_same_end(self.src, src) and _same_end(self.tgt, tgt)):
            return False
        if not (_is_sure(self.src, src) or _is_sure(self.tgt, tgt)):
            return False
        # Two copies that name one end each would together make it a tackle between these two.
        name_one_end = all((a[0] is None) != (b[0] is None) for a, b in ((src, tgt), (self.src, self.tgt)))
        return not (name_one_end and {self.src[0] or src[0], self.tgt[0] or tgt[0]} in friends)


def assign_dup_groups(
    store, listener_keys: dict[int, str], hulls: HullTimeline, tolerance: int, overrides: dict[str, dict] | None = None
) -> int:
    """Fill the store's dup_group column and name the ship-only ends of matched rows. Returns the groups found.

    ``overrides`` maps a ship-only actor key to the actor a curator chose for that label. It names
    the label's events that no copy names, and never decides which rows are copies of each other.
    """
    friends = _friends(store, listener_keys)
    groups = _match_direct(store, listener_keys, hulls, tolerance, friends)
    groups += _match_tackle(store, listener_keys, hulls, tolerance, friends)
    dup_col = store.column("dup_group")
    ends = [store.column("src"), store.column("tgt")]
    ship_only = [a.get("kind") == ActorKind.SHIP_ONLY for a in store.actors]
    for number, rows in enumerate(groups):
        for row in rows:
            dup_col[row] = number
        for column in ends:
            if any(ship_only[column[row]] for row in rows):
                _name_end(store, rows, column, overrides or {})
    return len(groups)


def _name_end(store, rows: list[int], column, overrides: dict[str, dict]) -> None:
    """Write one actor into every copy of an event: the one a copy names, else a curator's choice.

    The choice is made for what is left of a label, so it must not take events from the pilots
    that other logs name.
    """
    found = [store.actors[column[row]] for row in rows]
    chosen = next((actor for actor in found if actor.get("kind") != ActorKind.SHIP_ONLY), None)
    if chosen is None:
        chosen = next((overrides[actor["key"]] for actor in found if actor["key"] in overrides), None)
    if chosen is None:
        # Nobody knows the name. Share one label, if possible of a log that was involved: elimination
        # can still name that one.
        flags = store.column("flags")
        chosen = min(zip(rows, found), key=lambda copy: flags[copy[0]] & Flag.OBSERVED)[1]
    for row, actor in zip(rows, found):
        if actor["key"] != chosen["key"]:
            column[row] = store.labelled_actor_id(chosen, actor.get("raw"))


def _friends(store, listener_keys: dict[int, str]) -> set[frozenset]:
    """Pairs of listeners who shot one same pilot and never each other. Damage lines always name both ends.

    Smartbombs, and shots at one's own corporation, hit pilots who are no common enemy.
    """
    shot: dict[str, set[str]] = defaultdict(set)
    for kind, src, tgt, log_id, flags in zip(*(store.column(n) for n in ("kind", "src", "tgt", "log_id", "flags"))):
        me, shooter, target = listener_keys.get(log_id), store.actors[src], store.actors[tgt]
        if kind != Kind.DAMAGE or shooter["key"] != me or target.get("kind") != ActorKind.PILOT or flags & Flag.AOE:
            continue
        if target.get("corp") and target["corp"] == shooter.get("corp"):
            continue
        shot[me].add(target["key"])
    return {
        frozenset((a, b)) for a in shot for b in shot if a not in shot[b] and b not in shot[a] and shot[a] & shot[b]
    }


def _match_direct(
    store, listener_keys: dict[int, str], hulls: HullTimeline, tolerance: int, friends
) -> list[list[int]]:
    """Damage, reps, cap and ewar other than tackle between two logged listeners, as pairs of rows.

    A listener has a log for each time they logged in. Candidates go by listener, whichever of these logs they are in.
    """
    actors = store.actors
    t_col, kind_col = store.column("t"), store.column("kind")
    src_col, tgt_col = store.column("src"), store.column("tgt")
    amount_col, module_col = store.column("amount"), store.column("module")
    flags_col, log_col = store.column("flags"), store.column("log_id")
    listeners = dict.fromkeys(sorted(listener_keys.values()))  # by name, so that the upload order changes nothing

    def ship_of(actor: dict) -> str | None:
        return actor.get("ship") if actor.get("kind") == ActorKind.SHIP_ONLY else None

    pairs = []
    outgoing = _Pool()
    for i in range(len(store)):
        if kind_col[i] in TACKLE or flags_col[i] & Flag.OBSERVED:
            continue
        a_key = listener_keys.get(log_col[i])
        if actors[src_col[i]]["key"] == a_key:
            outgoing.add((a_key, kind_col[i], amount_col[i], module_col[i]), t_col[i], i)
    outgoing.finish()
    for i in range(len(store)):
        b_key = listener_keys.get(log_col[i])
        if kind_col[i] in TACKLE or flags_col[i] & Flag.OBSERVED or actors[tgt_col[i]]["key"] != b_key:
            continue
        src = actors[src_col[i]]
        src_ship = ship_of(src)
        if src["key"] in listeners:
            senders = [src["key"]]
        elif src_ship:
            senders = [key for key in listeners if hulls.compatible(key, src_ship, t_col[i])]
        else:
            continue

        def target_ok(row, b_key=b_key, src_ship=src_ship, t=t_col[i], kind=kind_col[i]):
            a_tgt = actors[tgt_col[row]]
            if a_tgt["key"] == b_key:
                return True
            a_ship = ship_of(a_tgt)
            if not a_ship or not hulls.compatible(b_key, a_ship, t):
                return False
            if not src_ship or kind in FRIENDLY_KINDS:
                return True
            # "Your neut hit Muninn" and "Muninn's neut hit you" from two friends whose hulls nobody named
            # are two events, see _is_sure.
            a_key = listener_keys[log_col[row]]
            return {a_key, b_key} not in friends and any(hulls.at(key, t) for key in (a_key, b_key))

        sigs = [(a_key, kind_col[i], amount_col[i], module_col[i]) for a_key in senders if a_key != b_key]
        match = outgoing.take(sigs, t_col[i], tolerance, target_ok)
        if match is not None:
            pairs.append([i, match])
    return pairs


def _match_tackle(
    store, listener_keys: dict[int, str], hulls: HullTimeline, tolerance: int, friends
) -> list[list[int]]:
    """Copies of the same scram or disrupt, from the logs of either end and of everybody who saw it.

    A tackle line has no amount or module to tell it by, only the time and the two ends.
    The best-named rows go first, so that a vague row joins an event that is already known, and
    of those the two ends' own rows, which miss nothing.
    """
    actors = store.actors
    t_col, kind_col = store.column("t"), store.column("kind")
    src_col, tgt_col = store.column("src"), store.column("tgt")
    flags_col, log_col = store.column("flags"), store.column("log_id")

    def end(actor: dict, t: int) -> tuple[str | None, str | None]:
        if actor.get("kind") == ActorKind.SHIP_ONLY:
            return None, actor.get("ship")
        if actor.get("kind") == ActorKind.PILOT:
            return actor["key"], hulls.at(actor["key"], t)
        return actor["key"], actor["key"]  # a structure or drone: no ship label stands for it

    batches: dict[tuple, list] = defaultdict(list)
    for i in range(len(store)):
        if kind_col[i] in TACKLE:
            src, tgt = end(actors[src_col[i]], t_col[i]), end(actors[tgt_col[i]], t_col[i])
            listener = listener_keys.get(log_col[i], "")
            onlooker = listener if flags_col[i] & Flag.OBSERVED and listener not in (src[0], tgt[0]) else None
            # By listener, not by log, so that neither the upload order nor a relog changes anything.
            batch = ((src[0] is None) + (tgt[0] is None), bool(onlooker), listener)
            batches[batch].append((i, src, tgt, onlooker))

    events: list[_Tackle] = []
    events_at: dict[tuple[int, int], list[int]] = defaultdict(list)
    for (_, _, listener), rows in sorted(batches.items(), key=lambda item: item[0]):
        options = []
        for i, src, tgt, onlooker in rows:
            near = []
            for shift in range(-tolerance, tolerance + 1):
                for number in events_at.get((kind_col[i], t_col[i] + shift), ()):
                    if listener not in events[number].listeners and events[number].fits(src, tgt, onlooker, friends):
                        near.append((abs(shift), number))
            options.append(sorted(near))
        for (i, src, tgt, onlooker), number in zip(rows, _pair_up(options)):
            if number is None:
                event = _Tackle(t_col[i])
                events_at[(kind_col[i], event.t)].append(len(events))
                events.append(event)
            else:
                event = events[number]
            event.src = (event.src[0] or src[0], event.src[1] or src[1])
            event.tgt = (event.tgt[0] or tgt[0], event.tgt[1] or tgt[1])
            event.rows.append(i)
            event.listeners.add(listener)
            if onlooker:
                event.onlookers.add(onlooker)
    return [event.rows for event in events if len(event.rows) > 1]


def _same_end(a: tuple, b: tuple) -> bool:
    """Can both be the same pilot? Two names must be equal; a ship alone must fit the pilot's hull, if known."""
    if a[0] is not None and b[0] is not None:
        return a[0] == b[0]
    return a[1] == b[1] or a[1] is None or b[1] is None


def _is_sure(a: tuple, b: tuple) -> bool:
    """Whether something speaks for two ends being the same, not just nothing against it.

    Without that, "you to Muninn" and "Muninn to you", from two friends whose hulls nobody named, would be one event.
    """
    return any(mine is not None and mine == other for mine, other in zip(a, b))


def _pair_up(options: list[list[tuple[int, int]]]) -> list[int | None]:
    """Pick an event for each row of one listener, from its (gap in seconds, event) options.

    The closest pairs go first. A row left without an event may push others to their next
    choice, so that scrams a second apart, in logs a second apart, all find a partner.
    """
    chosen: list[int | None] = [None] * len(options)
    taken: dict[int, int] = {}
    for _, event, row in sorted((gap, event, row) for row, near in enumerate(options) for gap, event in near):
        if chosen[row] is None and event not in taken:
            chosen[row], taken[event] = event, row
    for start, near in enumerate(options):
        if chosen[start] is not None or not near:
            continue
        reached: dict[int, int] = {}  # event → the row that would take it
        free = None
        queue = deque([start])
        while queue and free is None and len(reached) <= MAX_SWAPS:
            row = queue.popleft()
            for _, event in options[row]:
                if event not in reached:
                    reached[event] = row
                    if event not in taken:
                        free = event
                        break
                    queue.append(taken[event])
        while free is not None:
            row = reached[free]
            before, chosen[row] = chosen[row], free
            taken[free] = row
            free = before
    return chosen
