"""Fight aggregation (technical plan §5.5): timeline, per-pilot table, targets, drill-down.

One pass over the packed fight store. Pure Python: 250k events take well under a second.
"""

from collections import defaultdict
from dataclasses import dataclass

from fightlog.parser import ActorKind, Flag, Kind, Quality

from .identity import display_name

SERIES = (
    "damage_out",
    "damage_in",
    "friendly_fire",
    "ff_out",
    "ff_in",
    "missile_out",
    "rep_out",
    "rep_in",
    "cap_out",
    "cap_in",
    "neut_out",
    "neut_in",
    "nos_out",
    "nos_in",
    "jam_out",
    "jam_in",
    "tackle_out",
    "tackle_in",
)
REP_FIELD = {int(Kind.REP_SHIELD): "shield", int(Kind.REP_ARMOR): "armor", int(Kind.REP_HULL): "hull"}
K_DAMAGE, K_MISS = int(Kind.DAMAGE), int(Kind.MISS)
K_CAP, K_NEUT, K_NOS, K_JAM = int(Kind.CAP), int(Kind.NEUT), int(Kind.NOS), int(Kind.JAM)
K_TACKLE = (int(Kind.SCRAM), int(Kind.DISRUPT))
F_AOE, F_CAN_MISS, F_NON_SHIP, F_OBSERVED = (
    int(Flag.AOE),
    int(Flag.CAN_MISS),
    int(Flag.NON_SHIP_TARGET),
    int(Flag.OBSERVED),
)
MAX_WINDOW_BUCKETS = 20000  # a selected window wider than this is drawn over its events only
KILL_CLOCK_SLACK = 2  # seconds that a hit may be logged after the killmail it led to


def _missile_targets(actors: list[dict]) -> list[bool]:
    """Per actor: is it a charge in flight (a missile, bomb or probe)?

    Damage to these is its own figure. It is never damage to a ship, whatever ``include_non_ships`` says.
    """
    return [a.get("kind") == ActorKind.CHARGE for a in actors]


@dataclass
class Perspective:
    kind: str  # side, pilot, log
    value: str

    @classmethod
    def parse(cls, text: str | None, default_side: str) -> "Perspective":
        if text and ":" in text:
            kind, value = text.split(":", 1)
            if kind in ("side", "pilot", "log"):
                return cls(kind, value)
        return cls("side", default_side)

    def __str__(self) -> str:
        return f"{self.kind}:{self.value}"


def _new_row(key: str, info: dict) -> dict:
    return {
        "key": key,
        "name": info.get("name") or key,
        "kind": info.get("kind"),
        "side": info.get("side"),
        "ships": info.get("ships", ""),
        "corp": info.get("corp", ""),
        "alliance": info.get("alliance", ""),
        "has_log": bool(info.get("has_log")),
        "attributed": bool(info.get("attributed")),
        "hint": info.get("hint", ""),
        "damage_out": 0,
        "damage_in": 0,
        "ff_out": 0,
        "ff_in": 0,
        "missile_out": 0,
        "non_ship_out": 0,
        "hits": 0,
        "misses": 0,
        "quality": [0] * 7,
        "rep_out": {"shield": 0, "armor": 0, "hull": 0},
        "rep_in": {"shield": 0, "armor": 0, "hull": 0},
        "cap_out": 0,
        "cap_in": 0,
        "neut_out": 0,
        "neut_in": 0,
        "nos_out": 0,
        "nos_in": 0,
        "jam_out": 0,
        "jam_in": 0,
        "tackle_out": 0,
        "tackle_in": 0,
    }


def _hit(targets: dict[str, dict], key: str, shooter: str, t: int, amount: int, same_side: bool) -> None:
    """Count a hit in the targets table. ``other`` and ``own`` are the first and last hit by other sides and by the
    pilot's own."""
    tr = targets.get(key)
    if tr is None:
        tr = targets[key] = {"damage": 0, "ff": 0, "shooters": set(), "other": None, "own": None}
    by = "own" if same_side else "other"
    tr[by] = (tr[by][0] if tr[by] else t, t)
    tr["ff" if same_side else "damage"] += amount
    if not same_side:
        tr["shooters"].add(shooter)


def _death(kills: list[dict], key: str, first_hit: int, end: int, window: tuple[int, int] | None) -> int | None:
    """When a target died: the pilot's first loss since the first hit, if it is part of what the table covers.

    That is the selected window. Without one it is the whole fight, which a core kill is part of by definition, and a
    related kill only while the logs run.
    """
    losses = [kill for kill in kills if kill.get("victim_key") == key and kill["time"] >= first_hit - KILL_CLOCK_SLACK]
    if window is not None:
        losses = [kill for kill in losses if window[0] <= kill["time"] <= window[1]]
    else:
        losses = [kill for kill in losses if kill.get("role") != "related" or kill["time"] <= end]
    return max(min(kill["time"] for kill in losses), first_hit) if losses else None


def _target_rows(
    targets: dict[str, dict],
    reps: dict[str, list[tuple[int, int]]],
    participants: dict[str, dict],
    kills: list[dict],
    end: int | None,
    window: tuple[int, int] | None,
) -> list[dict]:
    """The targets table. Hits by the pilot's own side set the times only when nobody else hit the pilot."""
    rows = []
    for key, tr in targets.items():
        first, last = tr["other"] or tr["own"]
        died = _death(kills, key, first, end, window)
        stop = last if died is None else died
        rows.append(
            {
                "key": key,
                "name": participants.get(key, {}).get("name", key),
                "side": participants.get(key, {}).get("side"),
                "first_hit": first,
                "end": stop,
                "seconds": stop - first,
                "died": died is not None,
                "damage": tr["damage"],
                "ff": tr["ff"],
                "shooters": len(tr["shooters"]),
                "reps": sum(amount for t, amount in reps.get(key, ()) if first <= t <= stop),
            }
        )
    rows.sort(key=lambda r: (-r["damage"], -r["ff"]))
    return rows


def aggregate(
    store,
    participants: dict[str, dict],
    active_logs: set[int],
    perspective: Perspective,
    bucket: int = 10,
    include_non_ships: bool = False,
    kills: list[dict] | None = None,
    window: tuple[int, int] | None = None,
) -> dict:
    """Aggregate the active logs' events.

    ``participants`` maps every actor key to {"name", "kind", "side", "has_log", ...},
    with ship-only actors already mapped to the pilot they were attributed to via "alias".
    ``include_non_ships`` counts damage to drones and structures as damage dealt. Damage to
    missiles in flight never is: it has its own figure, ``missile_out``.
    ``window`` (first, last second, inclusive) narrows everything to that time span. It is
    applied before de-duplication, so a hit counts if any log's copy of it falls inside.
    """
    actors = store.actors
    alias = [participants.get(a["key"], {}).get("alias", a["key"]) for a in actors]
    side = [participants.get(k, {}).get("side") for k in alias]
    is_party = [k in participants and participants[k].get("party", True) for k in alias]
    is_missile = _missile_targets(actors)

    def in_perspective(i: int) -> bool:
        if perspective.kind == "side":
            return side[i] is not None and str(side[i]) == perspective.value
        if perspective.kind == "pilot":
            return alias[i] == perspective.value
        return False

    t_col, kind_col = store.column("t"), store.column("kind")
    src_col, tgt_col = store.column("src"), store.column("tgt")
    amount_col, quality_col, flags_col = store.column("amount"), store.column("quality"), store.column("flags")
    log_col, dup_col = store.column("log_id"), store.column("dup_group")
    n = len(store)
    rows: dict[str, dict] = {}
    targets: dict[str, dict] = {}
    reps: dict[str, list[tuple[int, int]]] = defaultdict(list)
    timeline: dict[int, list[int]] = defaultdict(lambda: [0] * len(SERIES))
    series_index = {name: i for i, name in enumerate(SERIES)}
    seen_dups: set[int] = set()
    start = end = None
    log_perspective = int(perspective.value) if perspective.kind == "log" and perspective.value.isdigit() else None
    log_listener_key = None
    if log_perspective is not None:
        log_listener_key = participants.get(f"__log:{log_perspective}", {}).get("key")

    def row(i: int) -> dict:
        key = alias[i]
        r = rows.get(key)
        if r is None:
            r = rows[key] = _new_row(key, participants.get(key, {"name": display_name(actors[i])}))
        return r

    for i in range(n):
        log_id = log_col[i]
        if log_id not in active_logs:
            continue
        if log_perspective is not None and log_id != log_perspective:
            continue
        t = t_col[i]
        if window is not None and not window[0] <= t <= window[1]:
            continue
        g = dup_col[i]
        if g >= 0:
            if g in seen_dups:
                continue
            seen_dups.add(g)
        start = t if start is None or t < start else start
        end = t if end is None or t > end else end
        kind, amount, flags = kind_col[i], amount_col[i], flags_col[i]
        s, d = src_col[i], tgt_col[i]
        # Only player-vs-player events count; non-ship targets (missiles, drones,
        # structures without a side) are tracked separately below.
        if not is_party[s] or not (is_party[d] or (kind == K_DAMAGE and flags & F_NON_SHIP)):
            continue
        if log_listener_key is not None:
            out = alias[s] == log_listener_key
            inc = alias[d] == log_listener_key
        else:
            out = in_perspective(s)
            inc = in_perspective(d)
        same_side = side[s] is not None and side[s] == side[d]
        bucket_row = timeline[(t // bucket) * bucket]
        src_row = row(s) if is_party[s] else None
        tgt_row = row(d) if is_party[d] else None
        if kind == K_DAMAGE:
            if is_missile[d]:
                if out:
                    bucket_row[series_index["missile_out"]] += amount
                if src_row:
                    src_row["missile_out"] += amount
                continue
            non_ship = bool(flags & F_NON_SHIP)
            if non_ship and not include_non_ships:
                if src_row:
                    src_row["non_ship_out"] += amount
                continue
            if same_side:
                bucket_row[series_index["friendly_fire"]] += amount if (out or inc) else 0
                bucket_row[series_index["ff_out"]] += amount if out else 0
                bucket_row[series_index["ff_in"]] += amount if inc else 0
                if src_row:
                    src_row["ff_out"] += amount
                if tgt_row:
                    tgt_row["ff_in"] += amount
                    _hit(targets, alias[d], alias[s], t, amount, same_side=True)
                continue
            if out:
                bucket_row[series_index["damage_out"]] += amount
            if inc:
                bucket_row[series_index["damage_in"]] += amount
            if src_row:
                src_row["damage_out"] += amount
                if flags & F_CAN_MISS:
                    src_row["hits"] += 1
                    q = quality_col[i]
                    if 0 < q < 7:
                        src_row["quality"][q] += 1
            if tgt_row:
                tgt_row["damage_in"] += amount
                _hit(targets, alias[d], alias[s], t, amount, same_side=False)
        elif kind == K_MISS:
            if src_row and not same_side:
                src_row["misses"] += 1
        elif kind in REP_FIELD:
            field = REP_FIELD[kind]
            if out:
                bucket_row[series_index["rep_out"]] += amount
            if inc:
                bucket_row[series_index["rep_in"]] += amount
            if src_row:
                src_row["rep_out"][field] += amount
            if tgt_row:
                tgt_row["rep_in"][field] += amount
                reps[alias[d]].append((t, amount))
        else:
            name = {K_CAP: "cap", K_NEUT: "neut", K_NOS: "nos", K_JAM: "jam"}.get(kind)
            if name is None and kind in K_TACKLE:
                name = "tackle"
            if name is None:
                continue
            value = 1 if name in ("jam", "tackle") else amount
            if out:
                bucket_row[series_index[f"{name}_out"]] += value
            if inc:
                bucket_row[series_index[f"{name}_in"]] += value
            if src_row:
                src_row[f"{name}_out"] += value
            if tgt_row:
                tgt_row[f"{name}_in"] += value

    labels = sorted(timeline)
    if labels and window is not None and (window[1] - window[0]) // bucket <= MAX_WINDOW_BUCKETS:
        # Show the whole selected window, quiet stretches included.
        full = list(range((window[0] // bucket) * bucket, (window[1] // bucket) * bucket + bucket, bucket))
    elif labels:
        full = list(range(labels[0], labels[-1] + bucket, bucket))
    else:
        full = []
    series = {name: [timeline[t][i] if t in timeline else 0 for t in full] for i, name in enumerate(SERIES)}
    pilot_rows = []
    for r in rows.values():
        shots = r["hits"] + r["misses"]
        r["hit_pct"] = round(100.0 * r["hits"] / shots, 1) if shots else None
        r["states"] = _cell_states(r)
        pilot_rows.append(r)
    pilot_rows.sort(key=lambda r: (r["side"] is None, r["side"] if r["side"] is not None else 99, -r["damage_out"]))
    totals: dict = defaultdict(lambda: defaultdict(int))
    for r in pilot_rows:
        side_key = "unknown" if r["side"] is None else str(r["side"])
        bucket_totals = totals[side_key]
        for field in ("damage_out", "damage_in", "ff_out", "cap_out", "neut_out", "jam_out", "tackle_out"):
            bucket_totals[field] += r[field]
        bucket_totals["rep_out"] += sum(r["rep_out"].values())
        bucket_totals["pilots"] += 1
    return {
        "bucket": bucket,
        "start": start,
        "end": end,
        "labels": full,
        "series": series,
        "pilots": pilot_rows,
        "targets": _target_rows(targets, reps, participants, kills or [], end, window),
        "totals": {k: dict(v) for k, v in totals.items()},
        "perspective": str(perspective),
        "window": list(window) if window else None,
    }


def _cell_states(r: dict) -> dict:
    if r["kind"] == "ship_only" and not r["attributed"]:
        base = "unattributed"
    elif r["has_log"]:
        base = "complete"
    else:
        base = "partial"
    states = {"default": base}
    if r["hits"] + r["misses"] == 0:
        states["hit_pct"] = "na"
    return states


def _perspective_keys(participants: dict[str, dict], perspective: Perspective) -> set[str]:
    """The actors that a perspective stands for: a side's, one pilot, or a log's listener."""
    if perspective.kind == "side":
        sides = {key: info.get("side") for key, info in participants.items()}
        return {key for key, side in sides.items() if side is not None and str(side) == perspective.value}
    if perspective.kind == "log":
        return {participants.get(f"__log:{perspective.value}", {}).get("key")}
    return {perspective.value}


def drilldown(
    store,
    participants: dict[str, dict],
    active_logs: set[int],
    start: int,
    end: int,
    key: str | None = None,
    kinds: set[int] | None = None,
    limit: int = 500,
    offset: int = 0,
    log_names: dict | None = None,
    perspective: Perspective | None = None,
    window: tuple[int, int] | None = None,
) -> dict:
    """The events from ``start`` to ``end``, inclusive: those the pilot ``key`` is part of, or else the ``perspective``.

    With the perspective, logs and window given to ``aggregate``, they hold all that its timeline counts in that time.
    """
    actors = store.actors
    alias = [participants.get(a["key"], {}).get("alias", a["key"]) for a in actors]
    whose = {key} if key else None  # None: everyone's
    if perspective is not None and not key:
        whose = _perspective_keys(participants, perspective)
        if perspective.kind == "log":
            active_logs = {log_id for log_id in active_logs if str(log_id) == perspective.value}
    out = []
    total = 0
    seen = set()
    for t, kind, src, tgt, module, amount, quality, flags, line_no, log_id, dup in store.rows():
        if log_id not in active_logs or (window is not None and not window[0] <= t <= window[1]):
            continue
        # The copies of an event can be seconds apart. It is in the bucket of the first, as in the timeline.
        if dup >= 0:
            if dup in seen:
                continue
            seen.add(dup)
        if t < start or t > end:
            continue
        if kinds and kind not in kinds:
            continue
        if whose is not None and alias[src] not in whose and alias[tgt] not in whose:
            continue
        total += 1
        if total <= offset or len(out) >= limit:
            continue
        out.append(
            {
                "t": t,
                "kind": Kind(kind).name.lower(),
                "src": participants.get(alias[src], {}).get("name") or display_name(actors[src]),
                "tgt": participants.get(alias[tgt], {}).get("name") or display_name(actors[tgt]),
                "src_raw": actors[src].get("raw", ""),
                "tgt_raw": actors[tgt].get("raw", ""),
                "module": store.module_name(module),
                "amount": amount,
                "quality": Quality(quality).name.replace("_", " ").title() if quality else "",
                "aoe": bool(flags & F_AOE),
                "observed": bool(flags & F_OBSERVED),
                "log": (log_names or {}).get(log_id, log_id),
                "line": line_no,
            }
        )
    return {"total": total, "offset": offset, "events": out}


def pilot_breakdown(
    store,
    participants: dict[str, dict],
    active_logs: set[int],
    key: str,
    include_non_ships: bool = False,
    only_log: int | None = None,
    window: tuple[int, int] | None = None,
) -> dict:
    """One pilot's weapons, targets, attackers, reps and ewar, counted by the same rules as ``aggregate``.

    A weapon's ``damage``, ``hits``, ``misses`` and ``quality`` add up to the pilot's row in the table. What the table
    leaves out of "Dmg out" is reported beside it: ``ff`` (friendly fire), ``missile`` (missiles in flight),
    ``non_ship`` (drones and structures, unless they are included) and ``other`` (NPCs and others outside
    the fight). Likewise ``damaged_by`` has who did "Dmg in", and ``ff_by`` who did "FF in", the pilot's own side.
    ``only_log`` mirrors a log perspective, under which the table counts that one log, and ``window`` the
    table's time window.
    """
    actors = store.actors
    alias = [participants.get(a["key"], {}).get("alias", a["key"]) for a in actors]
    side = [participants.get(k, {}).get("side") for k in alias]
    is_party = [k in participants and participants[k].get("party", True) for k in alias]
    is_missile = _missile_targets(actors)
    weapons: dict[str, dict] = defaultdict(
        lambda: {"damage": 0, "hits": 0, "misses": 0, "ff": 0, "missile": 0, "non_ship": 0, "other": 0}
    )
    qualities: dict[str, list[int]] = defaultdict(lambda: [0] * 7)
    targets: dict[str, int] = defaultdict(int)
    sources: dict[str, int] = defaultdict(int)
    own_side: dict[str, int] = defaultdict(int)
    reppers: dict[str, int] = defaultdict(int)
    ewar: dict[str, int] = defaultdict(int)
    seen = set()
    for t, kind, src, tgt, module, amount, quality, flags, _line_no, log_id, dup in store.rows():
        if log_id not in active_logs or (only_log is not None and log_id != only_log):
            continue
        if window is not None and not window[0] <= t <= window[1]:
            continue
        if dup >= 0:
            if dup in seen:
                continue
            seen.add(dup)
        s, d = alias[src], alias[tgt]
        if key not in (s, d) or not is_party[src]:
            continue
        name_s = participants.get(s, {}).get("name") or display_name(actors[src])
        name_d = participants.get(d, {}).get("name") or display_name(actors[tgt])
        same_side = side[src] is not None and side[src] == side[tgt]
        if kind == K_DAMAGE and s == key:
            weapon = store.module_name(module) or "?"
            w = weapons[weapon]
            non_ship = bool(flags & F_NON_SHIP)
            if is_missile[tgt]:
                w["missile"] += amount
            elif not is_party[tgt] and not non_ship:
                w["other"] += amount
            elif non_ship and not include_non_ships:
                w["non_ship"] += amount
            elif same_side:
                w["ff"] += amount
            else:
                w["damage"] += amount
                if flags & F_CAN_MISS:
                    w["hits"] += 1
                    if 0 < quality < 7:
                        qualities[weapon][quality] += 1
                targets[name_d] += amount
        elif not is_party[tgt]:
            continue
        elif kind == K_DAMAGE:
            if include_non_ships or not flags & F_NON_SHIP:
                (own_side if same_side else sources)[name_s] += amount
        elif kind == K_MISS:
            if s == key and not same_side:
                weapons[store.module_name(module) or "?"]["misses"] += 1
        elif kind in REP_FIELD and d == key:
            reppers[name_s] += amount
        elif kind in (K_NEUT, K_NOS, K_JAM) + K_TACKLE and d == key:
            ewar[f"{name_s} ({Kind(kind).name.lower()})"] += 1

    def top(d):
        return sorted(({"name": k, "value": v} for k, v in d.items()), key=lambda r: -r["value"])[:25]

    shown = (w for w in weapons.items() if any(w[1].values()))
    return {
        "weapons": sorted(
            ({"name": k, **v, "quality": qualities[k]} for k, v in shown),
            key=lambda r: (-r["damage"], -r["ff"], r["name"]),
        ),
        "targets": top(targets),
        "damaged_by": top(sources),
        "ff_by": top(own_side),
        "repped_by": top(reppers),
        "ewar_by": top(ewar),
    }
