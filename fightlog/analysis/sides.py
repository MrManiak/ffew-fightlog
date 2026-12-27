"""Side guessing (technical plan §5.4).

Evidence between groups (alliance, else corp, else the individual):
- hostile: targeted damage, neuts, nos, jams and tackle (+1 per event)
- nothing: AoE damage (smartbombs, bombs) — it hits friend and foe alike
- friendly: reps and cap transfers (+2), shared fleet membership (+5 per relation)
- killmails: victim vs each attacker, weighted by damage share; attackers of the same
  victim are friendly to each other. AoE-suspect attackers are left out.

Groups with Auth-owned characters or configured allies seed the friendly side. A
greedy signed clustering then places every other group, or leaves it Unknown. With no
seed at all, the most active hostile group anchors side 1 and the friendly side stays empty.

One of our pilots can also fly for the enemy. So a group with Auth-owned characters that fought the group with
the most of them seeds nothing, see ``owned_seeds``. Only its owned pilots are friendly then, each on his own.

A curator's moves come last. A group moved to our side is a seed like any other. A group moved to
another side seeds nothing: who else belongs together is still guessed from the evidence as if it had
not moved, so moving one group from side to side leaves the others where they were. Only a group that
the evidence couldn't place helps to place other Unknown groups once it is moved.
Validated against the 2026-10-25 reference fight (review response §2.2).
"""

from collections import Counter, defaultdict
from collections.abc import Callable
from dataclasses import dataclass, field, replace
from itertools import count

from fightlog.parser import Flag
from fightlog.parser.events import FRIENDLY_KINDS, HOSTILE_KINDS

HOSTILE_PER_EVENT = 1.0
FRIENDLY_PER_REP = 2.0
FRIENDLY_PER_FLEET = 5.0
KILLMAIL_HOSTILE = 50.0
KILLMAIL_COATTACK = 30.0
MIN_EVIDENCE = 3.0
FRIENDLY = 0
HINT_AOE_ONLY = "aoe_mutual_only"
# A stored move of a whole group is keyed by this and the group. No participant key starts like it.
GROUP_PREFIX = "g:"


@dataclass
class Party:
    key: str
    corp_id: int | None = None
    corp_ticker: str | None = None
    alliance_id: int | None = None
    alliance_ticker: str | None = None
    aa_owned: bool = False
    has_log: bool = False
    alone: bool = False  # the corporation is listed as an ally, and no part of its alliance's group

    @property
    def names(self) -> list[str]:
        """Everything the party's group can be called. The first is the group; the others are what it was called
        while ESI hadn't told us its IDs yet, or can be called once the corporation is in another alliance."""
        parts = (("a", self.alliance_id), ("at", self.alliance_ticker), ("c", self.corp_id), ("ct", self.corp_ticker))
        parts = parts[2:] if self.alone else parts
        return [f"{kind}:{value}" for kind, value in parts if value] or [f"i:{self.key}"]

    @property
    def group(self) -> str:
        return self.names[0]

    @property
    def home(self) -> str:
        """The group a registered pilot brings along: the alliance, also when the corporation stands on its own."""
        return replace(self, alone=False).group


def make_party(
    key, corp_id, corp_ticker, alliance_id, alliance_ticker, friendly_groups, aa_owned=False, has_log=False
) -> Party:
    """A corporation listed as an ally stands on its own: with its alliance it would get the alliance's side,
    or make the whole alliance friendly."""
    alone = f"c:{corp_id}" in friendly_groups
    return Party(key, corp_id, corp_ticker, alliance_id, alliance_ticker, aa_owned, has_log, alone)


def move_for(party: Party, moves) -> str | None:
    """The key of the stored move that covers a party: its own, else its group's."""
    keys = [party.key] + [GROUP_PREFIX + name for name in party.names]
    return next((key for key in keys if key in moves), None)


def pinned_groups(parties: dict[str, Party], moves: dict[str, int | None]) -> dict[str, int | None]:
    """Group → side (None = Unknown) for groups moved as a whole, or whose pilots were all moved to one side."""
    pilots_on = defaultdict(set)
    for party in parties.values():
        if party.key.startswith("p:"):
            key = move_for(party, moves)
            pilots_on[party.group].add(moves[key] if key else "not moved")
    pins = {group: sides.pop() for group, sides in pilots_on.items() if len(sides) == 1 and sides != {"not moved"}}
    for group in {party.group for party in parties.values()}:
        if GROUP_PREFIX + group in moves:
            pins.setdefault(group, moves[GROUP_PREFIX + group])
    return pins


@dataclass
class KillmailEvidence:
    victim: str | None  # party key
    attackers: list[tuple[str, float, bool]]  # (party key, damage share, aoe_suspect)


@dataclass
class SideResult:
    group_of: dict[str, str]  # party key → group; a pilot who is ``apart`` is his own
    side_of_group: dict[str, int]  # group → side index (0 = friendly)
    confidence: dict[str, float]
    hints: dict[str, str]
    friendly_groups: set[str] = field(default_factory=set)
    # Owned pilots who are friendly while their group is not → that group, whose side they fought on.
    apart: dict[str, str] = field(default_factory=dict)

    def side_of(self, key: str) -> int | None:
        group = self.group_of.get(key)
        return self.side_of_group.get(group) if group else None


def collect_interactions(store, parties: set[str]) -> tuple[Counter, Counter, Counter]:
    """(hostile, friendly, aoe) counters over (src key, tgt key), each dup group once."""
    actors = store.actors
    hostile, friendly, aoe = Counter(), Counter(), Counter()
    seen_groups = set()
    has_dup = "dup_group" in store.names
    cols = [store.column(c) for c in ("kind", "src", "tgt", "flags")]
    dup_col = store.column("dup_group") if has_dup else None
    for i in range(len(store)):
        if dup_col is not None and dup_col[i] >= 0:
            if dup_col[i] in seen_groups:
                continue
            seen_groups.add(dup_col[i])
        kind, src, tgt, flags = cols[0][i], cols[1][i], cols[2][i], cols[3][i]
        src_key, tgt_key = actors[src]["key"], actors[tgt]["key"]
        if src_key not in parties or tgt_key not in parties or src_key == tgt_key:
            continue
        if flags & Flag.AOE:
            aoe[(src_key, tgt_key)] += 1
        elif kind in HOSTILE_KINDS:
            hostile[(src_key, tgt_key)] += 1
        elif kind in FRIENDLY_KINDS:
            friendly[(src_key, tgt_key)] += 1
    return hostile, friendly, aoe


def owned_seeds(
    parties: dict[str, Party], listed: set[str], pins: dict[str, int | None], hostile: Callable, friendly: Callable
) -> set[str]:
    """The groups that registered pilots bring to our side. ``hostile`` and ``friendly`` give the evidence between two.

    We are the group with the most registered pilots, and of several such groups the one where more of them uploaded
    a log. If that doesn't tell either, all of these are ours: a wrong guess would make our own side hostile.
    Any other group comes along, the closest one first, unless it and we, or those before it, did each other more harm
    than good. Another group that a curator listed or moved is where he wants it, and says nothing about the rest.
    """
    owned = [party for party in parties.values() if party.aa_owned]
    pilots, logs = Counter(party.home for party in owned), Counter(party.home for party in owned if party.has_log)
    rank = {home: (pilots[home], logs[home]) for home in pilots}
    top = max((rank[home] for home in rank if home not in pins), default=None)
    seeds = {home for home in rank if home not in pins and rank[home] == top}
    ours = seeds | {party.group for party in owned if party.home in seeds}
    ours -= set(pins)
    waiting = {home for home in rank if home not in seeds | listed and pins.get(home) is None}
    while waiting:
        against = {home: sum(hostile(home, group) for group in ours) for home in waiting}
        beside = {home: sum(friendly(home, group) for group in ours) for home in waiting}
        order = {home: (beside[home] - against[home], rank[home]) for home in waiting}
        closest = {home for home in waiting if order[home] == max(order.values())}
        joined = {home for home in closest if against[home] < MIN_EVIDENCE or against[home] <= beside[home]}
        seeds |= joined
        ours |= joined - set(pins)
        waiting -= closest
    return seeds


def _number_sides(
    side_of: dict[str, int],
    group_of: dict[str, str],
    pins: dict[str, int | None],
    used: set[int],
    shown: dict[str, int],
) -> dict[int, int]:
    """Number the guessed hostile sides 1..n in order of size, leaving out those everybody was moved away from.

    A curator picks a side by who is on it. So a number that someone was moved to stays with the pilots shown
    there, and no other side gets the number of a group that was moved.
    """
    stayed = {g: side for g, side in side_of.items() if side != FRIENDLY and g not in pins}
    pilots = Counter()
    for key, number in shown.items():
        side = stayed.get(group_of.get(key))
        if side is not None and number != FRIENDLY:
            pilots[(side, number)] += 1
    numbers: dict[int, int] = {}
    seen = set()
    for (side, number), _ in sorted(pilots.items(), key=lambda kv: (-kv[1], kv[0])):
        if side not in seen and number in used and number not in numbers.values():
            numbers[side] = number
        seen.add(side)
    # Without an earlier build there is nothing to tell the sides apart by but their size.
    reserved = {number for number in pins.values() if number} if shown else set()
    sizes = Counter(side for side in side_of.values() if side != FRIENDLY)
    for side, _ in sorted(sizes.items(), key=lambda kv: (-kv[1], kv[0])):
        if side in numbers or side not in stayed.values():
            continue
        own = {pins.get(g) for g, s in side_of.items() if s == side}
        numbers[side] = next(n for n in count(1) if n not in numbers.values() and n not in reserved - own)
    return numbers


def guess_sides(
    parties: dict[str, Party],
    hostile_events: Counter,
    friendly_events: Counter,
    aoe_events: Counter,
    fleet_pairs: list[tuple[str, str]],
    killmails: list[KillmailEvidence],
    friendly_groups: set[str],
    pinned: dict[str, int | None] | None = None,
    min_confidence: float = 0.3,
    shown: dict[str, int] | None = None,
    named: set[int] = frozenset(),
) -> SideResult:
    """``pinned`` holds the stored moves: party key, or GROUP_PREFIX + group → side (None = Unknown). A move of one
    pilot says nothing about the group, so placing that pilot is up to the caller. ``shown`` is the side the last
    build guessed for each party, ``named`` the sides a curator gave a name, which stays with the pilots shown there."""
    group_of = {key: party.group for key, party in parties.items()}
    hostile: dict[tuple[str, str], float] = defaultdict(float)
    friendly: dict[tuple[str, str], float] = defaultdict(float)
    aoe_dir: Counter = Counter()

    def pair(a, b):
        return (a, b) if a <= b else (b, a)

    def groups(a_key, b_key):
        a, b = group_of.get(a_key), group_of.get(b_key)
        if a is None or b is None or a == b:
            return None
        return a, b

    for (src, tgt), n in hostile_events.items():
        g = groups(src, tgt)
        if g:
            hostile[pair(*g)] += n * HOSTILE_PER_EVENT
    for (src, tgt), n in friendly_events.items():
        g = groups(src, tgt)
        if g:
            friendly[pair(*g)] += n * FRIENDLY_PER_REP
    for (src, tgt), n in aoe_events.items():
        g = groups(src, tgt)
        if g:
            aoe_dir[g] += n
    for a, b in fleet_pairs:
        g = groups(a, b)
        if g:
            friendly[pair(*g)] += FRIENDLY_PER_FLEET
    log_hostile, log_friendly = dict(hostile), dict(friendly)
    coattack: dict[tuple[str, str], float] = defaultdict(float)
    for km in killmails:
        kept = [(group_of[k], share) for k, share, suspect in km.attackers if not suspect and k in group_of]
        victim_group = group_of.get(km.victim) if km.victim else None
        if victim_group:
            for g, share in kept:
                if g != victim_group:
                    hostile[pair(victim_group, g)] += KILLMAIL_HOSTILE * share
        for i, (g1, s1) in enumerate(kept):
            for g2, s2 in kept[i + 1 :]:
                if g1 != g2:
                    coattack[pair(g1, g2)] += KILLMAIL_COATTACK * min(s1, s2)
    for key, value in coattack.items():
        # Shooting the same third party doesn't make two groups friends when our logs
        # show them shooting each other.
        if log_hostile.get(key, 0.0) < MIN_EVIDENCE:
            friendly[key] += value

    all_groups = set(group_of.values())
    pins = pinned_groups(parties, pinned or {})
    away = {g: side for g, side in pins.items() if side not in (None, FRIENDLY)}

    def w(table, a, b):
        return table.get(pair(a, b), 0.0)

    # Two of our groups can have shot each other. That doesn't undo the kills they made together, as it did above.
    seeds = owned_seeds(
        parties,
        friendly_groups,
        pins,
        lambda a, b: w(hostile, a, b),
        lambda a, b: w(log_friendly, a, b) + w(coattack, a, b),
    )
    seeds = (seeds | friendly_groups) & all_groups
    seeds |= {g for g, side in pins.items() if side == FRIENDLY}
    side_of: dict[str, int] = {g: FRIENDLY for g in seeds - set(away)}
    fixed = set(side_of) | set(away)

    totals = Counter()
    for (a, b), v in list(hostile.items()) + list(friendly.items()):
        totals[a] += v
        totals[b] += v
    order = sorted((g for g in all_groups if g not in side_of), key=lambda g: (-totals[g], g))
    anchors = set()
    if not side_of:
        # Nobody we know took part (logs uploaded for others): anchor the most active group
        # with enough hostile evidence on side 1, so the rest can be placed around it.
        hostile_weight = Counter()
        for (a, b), v in hostile.items():
            hostile_weight[a] += v
            hostile_weight[b] += v
        first = next((g for g in order if hostile_weight[g] >= MIN_EVIDENCE), None)
        if first is not None:
            side_of[first] = 1
            anchors.add(first)
    confidence: dict[str, float] = {}

    def settle(groups: list[str]) -> None:
        """Place each group on the side it has the best ties to, or on a new one, or nowhere."""
        n_sides = max(side_of.values(), default=0) + 1
        for _ in range(3):
            for g in groups:
                if g in anchors:
                    continue
                scores: dict[int, float] = defaultdict(float)
                hostile_total = 0.0
                for other, side in side_of.items():
                    if other == g:
                        continue
                    scores[side] += w(friendly, g, other) - w(hostile, g, other)
                    hostile_total += w(hostile, g, other)
                if totals[g] < MIN_EVIDENCE:
                    side_of.pop(g, None)
                    continue
                ranked = sorted(scores.items(), key=lambda kv: -kv[1])
                best_side, best = ranked[0] if ranked else (None, -1.0)
                if best > 0:
                    side_of[g] = best_side
                elif hostile_total >= MIN_EVIDENCE:
                    neutral = [s for s, v in ranked if s != FRIENDLY and v >= 0]
                    if neutral:
                        side_of[g] = neutral[0]
                    else:
                        current = side_of.get(g)
                        if current is None or current == FRIENDLY:
                            side_of[g] = n_sides
                            n_sides += 1
                else:
                    side_of.pop(g, None)

        # Confidence: evidence consistent with the placement (friendly with its own side,
        # hostile to the others) against evidence that contradicts it.
        for g in [g for g in side_of if g in groups]:
            support = against = 0.0
            for other, side in side_of.items():
                if other == g:
                    continue
                if side == side_of[g]:
                    support += w(friendly, g, other)
                    against += w(hostile, g, other)
                else:
                    support += w(hostile, g, other)
                    against += w(friendly, g, other)
            total = support + against
            confidence[g] = max(0.0, (support - against) / total) if total else 0.0
            if confidence[g] < min_confidence:
                side_of.pop(g)

    settle(order)
    used = {side for side in (pinned or {}).values() if side}
    if any(named):  # else an unnamed side could move up to a number that has a name
        used |= named | set((shown or {}).values())
    numbers = _number_sides(side_of, group_of, pins, used, shown or {})
    unsettled = [g for g in order if g not in side_of]
    side_of = {g: FRIENDLY if side == FRIENDLY else numbers[side] for g, side in side_of.items() if g not in pins}
    side_of.update({g: side for g, side in pins.items() if side is not None})
    # A group the evidence couldn't place was no help so far. Now that a curator placed it, its ties count too.
    placed = [g for g in unsettled if g in away]
    settle([g for g in unsettled if g not in pins and any(w(friendly, g, p) or w(hostile, g, p) for p in placed)])
    confidence.update({g: 1.0 for g in fixed})
    # An owned pilot is friendly, whatever became of the group. Only a curator can say otherwise.
    apart = {
        key: party.group
        for key, party in parties.items()
        if party.aa_owned and side_of.get(party.group) != FRIENDLY and move_for(party, pinned or {}) is None
    }
    for key in apart:
        group_of[key] = f"i:{key}"
        side_of[group_of[key]], confidence[group_of[key]] = FRIENDLY, 1.0

    friendly_set = {g for g, s in side_of.items() if s == FRIENDLY}
    hints: dict[str, str] = {}
    for g in all_groups - set(side_of):
        mutual = any(aoe_dir[(g, f)] and aoe_dir[(f, g)] for f in friendly_set)
        touched = any(w(hostile, g, f) or w(friendly, g, f) for f in friendly_set)
        if mutual and not touched:
            hints[g] = HINT_AOE_ONLY
    return SideResult(group_of, side_of, confidence, hints, friendly_set, apart)
