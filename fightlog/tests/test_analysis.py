"""Analysis core: store, engagements, offsets, dedupe, hulls, sides, attribution, aggregation."""

import random
import sys
import time
from collections import Counter
from unittest import TestCase

from fightlog.analysis.aggregate import Perspective, aggregate, drilldown, pilot_breakdown
from fightlog.analysis.attribution import ShipOnlyActor, attribute, parse_ship_only_key
from fightlog.analysis.dedupe import MAX_SWAPS, _pair_up, assign_dup_groups
from fightlog.analysis.engagements import (
    build_store,
    engagements_for_log,
    is_pvp,
    name_misses,
    pilot_keys,
    pvp_rows,
    split_engagements,
    trim,
)
from fightlog.analysis.hulls import HullTimeline
from fightlog.analysis.identity import FRIENDLY_ACT, HOSTILE_ACT, actor_dict, actor_key, display_name, polarity
from fightlog.analysis.offsets import estimate_offsets, pair_offset
from fightlog.analysis.sides import KillmailEvidence, Party, collect_interactions, guess_sides
from fightlog.analysis.store import FIGHT_COLUMNS, BlobTooLarge, EventStore
from fightlog.parser import Actor, ActorKind, Event, Flag, Kind, ParsedLog, Quality

LISTENER = Actor(ActorKind.LISTENER, name="Me", raw="you")


def pilot(name, corp="AAA", ship="Rifter"):
    return Actor(ActorKind.PILOT, name=name, ship=ship, corp=corp, raw=f"{name}[{corp}]({ship})")


def ev(t, kind=Kind.DAMAGE, src=LISTENER, tgt=None, amount=100, module="Gun", flags=Flag.CAN_MISS):
    return Event(t, kind, src, tgt or pilot("Enemy"), module, amount, Quality.HITS, flags, t)


def fight_store(rows, actors):
    """rows: (t, kind, src_key, tgt_key, module, amount, flags, log_id)."""
    store = EventStore(FIGHT_COLUMNS)
    index = {a["key"]: a for a in actors}
    for t, kind, src, tgt, module, amount, flags, log_id in rows:
        store.append(
            t=t,
            kind=int(kind),
            src=store.actor_id(index[src]),
            tgt=store.actor_id(index[tgt]),
            module=store.module_id(module),
            amount=amount,
            quality=3,
            flags=int(flags),
            line_no=t,
            log_id=log_id,
            dup_group=-1,
        )
    return store


class StoreTest(TestCase):
    def test_roundtrip_and_slice(self):
        store = EventStore(meta={"hulls": [["p:A", "Loki", 1, 2]]})
        a = store.actor_id({"key": "p:A", "kind": "pilot"})
        self.assertEqual(store.actor_id({"key": "p:A"}), a)
        store.append(t=10, kind=0, src=a, tgt=a, module=store.module_id("Gun"), amount=5, quality=3, flags=1, line_no=1)
        store.append(t=11, kind=1, src=a, tgt=a, module=store.module_id(None), amount=0, quality=0, flags=0, line_no=2)
        decoded = EventStore.decode(store.encode())
        self.assertEqual(list(decoded.rows()), list(store.rows()))
        self.assertEqual(decoded.meta, store.meta)
        self.assertEqual(decoded.module_name(0), "Gun")
        self.assertIsNone(decoded.module_name(-1))
        self.assertEqual(len(decoded.slice(1, 2)), 1)

    def test_entries_with_another_label_are_the_same_actor(self):
        store = EventStore()
        loki = {"key": "p:A", "kind": "pilot", "name": "A", "raw": "A[X](Loki)"}
        first, other = store.actor_id(loki), store.labelled_actor_id(loki, "Loki")
        self.assertEqual(store.actors[other], {**loki, "raw": "Loki"})
        self.assertEqual(store.labelled_actor_id(store.actors[other], "Loki"), other)
        self.assertEqual(store.labelled_actor_id(loki, "A[X](Loki)"), first)
        self.assertEqual(store.actors[store.labelled_actor_id(loki, None)]["raw"], "")
        store.append(t=1, src=other, tgt=first)
        for copy in (store, EventStore.decode(store.encode()), store.slice(0, 1)):
            self.assertEqual(copy.actor_id({"key": "p:A"}), first)
            self.assertEqual(copy.actors[copy.column("src")[0]]["raw"], "Loki")

    def test_picked_rows_know_only_their_own_actors_and_modules(self):
        store = EventStore(FIGHT_COLUMNS, meta={"hulls": [["p:A", "Loki", 1, 2]]})
        a, b, c = (store.actor_id({"key": f"p:{name}", "raw": name}) for name in "ABC")
        other_b = store.labelled_actor_id({"key": "p:B"}, "Loki")
        for t, src, tgt, module in ((1, a, b, "Gun"), (2, c, other_b, "Scram"), (3, b, c, None)):
            store.append(t=t, src=src, tgt=tgt, module=store.module_id(module), log_id=t * 10)
        part = store.pick([1, 2])
        self.assertEqual([actor["raw"] for actor in part.actors], ["B", "C", "Loki"])
        self.assertEqual((part.modules, part.meta), (["Scram"], {}))

        def read(rows):
            return [
                (
                    row["t"],
                    rows.actors[row["src"]],
                    rows.actors[row["tgt"]],
                    rows.module_name(row["module"]),
                    row["log_id"],
                )
                for row in (dict(zip(rows.names, values)) for values in rows.rows())
            ]

        self.assertEqual(read(EventStore.decode(part.encode())), read(store)[1:])
        self.assertEqual(part.actor_id({"key": "p:B"}), 0)
        self.assertEqual(len(store.pick([])), 0)
        self.assertEqual(len(store.actors), 4)

    def test_blob_limit(self):
        store = EventStore()
        for i in range(2000):
            store.append(
                t=random.randrange(10**9),
                kind=0,
                src=0,
                tgt=0,
                module=-1,
                amount=random.randrange(10**6),
                quality=0,
                flags=0,
                line_no=i,
            )
        with self.assertRaises(BlobTooLarge):
            store.encode(max_bytes=100)


class IdentityTest(TestCase):
    def test_keys(self):
        self.assertEqual(actor_key(LISTENER, 1, HOSTILE_ACT), "p:Me")
        self.assertEqual(actor_key(pilot("A"), 1, HOSTILE_ACT), "p:A")
        self.assertEqual(
            actor_key(Actor(ActorKind.SHIP_ONLY, ship="Loki", raw="Loki"), 7, FRIENDLY_ACT), "s:7:friendly_act:Loki"
        )
        self.assertEqual(actor_key(Actor(ActorKind.DRONE, name="Warrior II", owner="Bob"), 1, HOSTILE_ACT), "p:Bob")
        self.assertEqual(actor_key(Actor(ActorKind.DRONE, name="Hornet", corp="X"), 1, HOSTILE_ACT), "d:X:Hornet")
        self.assertEqual(actor_key(Actor(ActorKind.NPC, name="Rat"), 1, HOSTILE_ACT), "n:Rat")
        self.assertEqual(actor_key(Actor(ActorKind.STRUCTURE, name="Keep"), 1, HOSTILE_ACT), "st:Keep")
        self.assertEqual(actor_key(Actor(ActorKind.CHARGE, name="HAM", corp="X"), 1, HOSTILE_ACT), "c:X:HAM")
        self.assertEqual(actor_key(Actor(ActorKind.EMPTY), 1, HOSTILE_ACT), "e:")
        self.assertEqual(actor_key(Actor(ActorKind.UNKNOWN, name="?x"), 1, HOSTILE_ACT), "u:?x")
        self.assertEqual(polarity(ev(1, Kind.REP_SHIELD)), FRIENDLY_ACT)
        self.assertEqual(polarity(ev(1, flags=Flag.OBSERVED)), "observed")

    def test_actor_dict_and_display(self):
        d = actor_dict(Actor(ActorKind.DRONE, name="Warrior II", owner="Bob", raw="w"), "p:Bob")
        self.assertEqual((d["kind"], d["name"]), ("pilot", "Bob"))
        self.assertNotIn("ship", d)
        listener = actor_dict(LISTENER, "p:Me", "Me")
        self.assertTrue(listener["listener"])
        self.assertEqual(display_name({"key": "s:1:x:Loki", "kind": "ship_only", "ship": "Loki"}), "Unknown Loki")
        self.assertEqual(display_name({"key": "k"}), "k")


class EngagementTest(TestCase):
    def test_pvp_filter_and_gap_split(self):
        npc = Actor(ActorKind.NPC, name="Rat")
        events = [ev(t) for t in range(0, 10)] + [ev(20, tgt=npc)] + [ev(t) for t in range(1000, 1004)]
        self.assertFalse(is_pvp(events[10]))
        groups = split_engagements(events, gap_seconds=300, min_events=5)
        self.assertEqual([len(g) for g in groups], [10])
        observed = ev(
            5,
            src=Actor(ActorKind.SHIP_ONLY, ship="Crow", raw="Crow"),
            tgt=Actor(ActorKind.SHIP_ONLY, ship="Loki", raw="Loki"),
            flags=Flag.OBSERVED,
        )
        self.assertTrue(is_pvp(observed))

    def test_store_records_hulls_and_pilot_keys(self):
        events = [ev(1, tgt=pilot("A", ship="Loki")), ev(9, tgt=pilot("A", ship="Loki")), ev(5, tgt=pilot("B"))]
        store = build_store(events, log_id=3, listener_name="Me")
        self.assertEqual(pilot_keys(store), ["p:A", "p:B", "p:Me"])
        self.assertIn(["p:A", "Loki", 1, 9], store.meta["hulls"])


class OpenMissTest(TestCase):
    """Misses on a name that the log itself can't place: it may be a pilot, or an NPC the catalog doesn't know."""

    STRANGER = Actor(ActorKind.UNKNOWN, name="Stranger", raw="Stranger")

    def miss(self, t, other=STRANGER, incoming=False):
        ends = (other, LISTENER) if incoming else (LISTENER, other)
        return ev(t, Kind.MISS, *ends, amount=0)

    def engagements(self, events, min_events=5, **kwargs):
        parsed = ParsedLog("Me", None, sorted(events, key=lambda e: e.t))
        return engagements_for_log(parsed, 1, 300, min_events, **kwargs)

    def times(self, stores):
        return [list(store.column("t")) for store in stores]

    def names(self, store):
        """(time, source, target) of each row, by key."""
        ends = zip(store.column("t"), store.column("src"), store.column("tgt"))
        return [(t, store.actors[src]["key"], store.actors[tgt]["key"]) for t, src, tgt in ends]

    def test_they_come_along_with_the_engagement_around_them(self):
        hits = [ev(t) for t in (100, 110, 120, 130, 140)]
        misses = [self.miss(t, incoming=t % 2) for t in (50, 99, 100, 115, 121, 140, 141, 200)]
        (store,) = self.engagements(hits + misses)
        self.assertEqual(list(store.column("t")), [100, 100, 110, 115, 120, 121, 130, 140, 140])
        self.assertEqual(len(pvp_rows(store)), 5)
        self.assertEqual(pilot_keys(store), ["p:Enemy", "p:Me"])

    def test_they_make_no_engagement(self):
        misses = [self.miss(t) for t in range(100, 120)]
        self.assertFalse(any(is_pvp(e) for e in misses))
        self.assertEqual(self.engagements(misses), [])
        self.assertEqual(self.engagements(misses + [ev(t) for t in (100, 105, 110, 119)]), [])

    def test_they_bridge_no_gap(self):
        hits = [ev(t) for start in (0, 500) for t in range(start, start + 5)]
        stores = self.engagements(hits + [self.miss(t) for t in range(2, 503, 100)])
        self.assertEqual(self.times(stores), [[0, 1, 2, 2, 3, 4], [500, 501, 502, 502, 503, 504]])

    def test_they_do_not_bring_back_what_is_left_next_to_a_purged_fight(self):
        """Three hits after it are too few, however many misses are among them."""
        hits = [ev(t) for t in (*range(100, 110), 150, 155, 160)]
        misses = [self.miss(t) for t in (104, *range(150, 160))]
        purged = {"skip_ranges": [[100, 109]], "seen_until": 109}
        self.assertEqual(self.engagements(hits + misses, **purged), [])
        kept = self.engagements(hits + misses, min_events=3, **purged)
        self.assertEqual([times[0] for times in self.times(kept)], [150])
        self.assertEqual([len(pvp_rows(store)) for store in kept], [3])

    def test_a_slice_starts_and_ends_with_pvp(self):
        (store,) = self.engagements([*map(ev, range(100, 110)), self.miss(103), self.miss(107)])
        self.assertEqual(list(trim(store.slice(0, 5)).column("t")), [100, 101, 102, 103, 103])
        only_misses_left = store.slice(4, 5)
        self.assertEqual(len(pvp_rows(only_misses_left)), 0)
        self.assertEqual(len(trim(only_misses_left)), 0)
        between = build_store([self.miss(1), ev(2), self.miss(3), ev(4), self.miss(5)], 1, "Me")
        self.assertEqual(list(trim(between).column("t")), [2, 3, 4])

    def test_the_pilot_of_that_name_gets_them(self):
        ours = build_store([ev(1), self.miss(2), self.miss(3, incoming=True), ev(4)], 1, "Me")
        theirs = build_store([ev(1, tgt=pilot("Stranger", corp="SLY", ship="Loki"))], 2, "Friend")
        for stores in ([ours, theirs], [theirs, ours]):
            named = name_misses(stores)[stores.index(ours)]
            self.assertEqual(
                self.names(named),
                [(1, "p:Me", "p:Enemy"), (2, "p:Me", "p:Stranger"), (3, "p:Stranger", "p:Me"), (4, "p:Me", "p:Enemy")],
            )
        # The stored engagement stays as it is: the other log can go again.
        self.assertEqual(self.names(ours)[1], (2, "p:Me", "u:Stranger"))

    def test_nobody_else_gets_them_and_they_leave_nothing_behind(self):
        ours = build_store([ev(1), self.miss(2), self.miss(3, incoming=True), ev(4)], 1, "Me")
        rat = Actor(ActorKind.NPC, name="Stranger", raw="Stranger")
        theirs = build_store([ev(1, tgt=pilot("stranger")), ev(2, src=rat, tgt=LISTENER)], 2, "Friend")
        named, other = name_misses([ours, theirs])
        self.assertEqual(self.names(named), [(1, "p:Me", "p:Enemy"), (4, "p:Me", "p:Enemy")])
        self.assertEqual([actor["key"] for actor in named.actors], ["p:Me", "p:Enemy"])
        self.assertEqual(self.names(other), self.names(theirs))

    def test_somebody_who_only_watched_is_not_in_the_fight_for_such_a_miss(self):
        friend, enemy = pilot("Friend"), pilot("Enemy")
        seen = [ev(t, Kind.SCRAM, enemy, friend, flags=Flag.OBSERVED) for t in (1, 3)]
        (named,) = name_misses([build_store([seen[0], self.miss(2), seen[1]], 1, "Me")])
        self.assertEqual(sorted(actor["key"] for actor in named.actors), ["p:Enemy", "p:Friend"])
        self.assertEqual(self.names(named), [(1, "p:Enemy", "p:Friend"), (3, "p:Enemy", "p:Friend")])

    def test_a_pilot_of_the_other_half_of_a_split_fight_is_not_in_this_one(self):
        store = build_store([ev(1), self.miss(2), ev(3), ev(4, tgt=pilot("Stranger"))], 1, "Me")
        (named,) = name_misses([store.slice(0, 3)])
        self.assertEqual(self.names(named), [(1, "p:Me", "p:Enemy"), (3, "p:Me", "p:Enemy")])


class OffsetsTest(TestCase):
    def test_pair_offset(self):
        a = [(t, ("sig", t % 7)) for t in range(100, 160)]
        b = [(t + 3, sig) for t, sig in a]
        self.assertEqual(pair_offset(a, b, 10), (3, 60))
        self.assertEqual(pair_offset(a, [], 10), (0, 0))

    def test_estimate_offsets(self):
        actors = [{"key": "p:A", "kind": "pilot"}, {"key": "p:B", "kind": "pilot"}]
        rows = []
        for i, t in enumerate(range(1000, 1060, 2)):
            rows.append((t, Kind.DAMAGE, "p:A", "p:B", "Gun", 100 + i, 0, 1))
            rows.append((t + 4, Kind.DAMAGE, "p:A", "p:B", "Gun", 100 + i, 0, 2))
        store = fight_store(sorted(rows), actors)
        offsets, evidence = estimate_offsets(store, {1: "p:A", 2: "p:B"}, 10)
        self.assertEqual(offsets[2] - offsets[1], 4)
        self.assertTrue(evidence)
        self.assertEqual(estimate_offsets(store, {1: "p:A"}, 10)[0], {1: 0})


class DedupeTest(TestCase):
    def setUp(self):
        self.actors = [
            {"key": "p:A", "kind": "pilot"},
            {"key": "p:B", "kind": "pilot"},
            {"key": "s:2:friendly_act:Loki", "kind": "ship_only", "ship": "Loki", "raw": "Loki"},
            {"key": "s:1:observed:Nighthawk", "kind": "ship_only", "ship": "Nighthawk", "raw": "Nighthawk"},
            {"key": "s:1:observed:Sleipnir", "kind": "ship_only", "ship": "Sleipnir", "raw": "Sleipnir"},
            {"key": "s:2:hostile_act:Nighthawk", "kind": "ship_only", "ship": "Nighthawk", "raw": "Nighthawk"},
            {"key": "s:3:observed:Nighthawk", "kind": "ship_only", "ship": "Nighthawk", "raw": "Nighthawk"},
            {"key": "s:3:observed:Sleipnir", "kind": "ship_only", "ship": "Sleipnir", "raw": "Sleipnir"},
        ]

    def test_direct_ship_only_and_observed_matches(self):
        rows = [
            (100, Kind.DAMAGE, "p:A", "p:B", "Gun", 50, 0, 1),  # A's log
            (101, Kind.DAMAGE, "p:A", "p:B", "Gun", 50, 0, 2),  # B's log, 1 s later
            (200, Kind.REP_SHIELD, "p:A", "p:B", "Booster", 250, 0, 1),
            (200, Kind.REP_SHIELD, "s:2:friendly_act:Loki", "p:B", "Booster", 250, 0, 2),
            (300, Kind.SCRAM, "s:1:observed:Nighthawk", "s:1:observed:Sleipnir", None, 0, Flag.OBSERVED, 1),
            (300, Kind.SCRAM, "s:2:hostile_act:Nighthawk", "p:B", None, 0, 0, 2),
            (300, Kind.SCRAM, "s:3:observed:Nighthawk", "s:3:observed:Sleipnir", None, 0, Flag.OBSERVED, 3),
            (400, Kind.DAMAGE, "p:A", "p:B", "Gun", 99, 0, 1),  # no copy in B's log
        ]
        store = fight_store(rows, self.actors)
        hulls = HullTimeline()
        hulls.add("p:A", "Loki", 0, 500, "peer_log")
        hulls.add("p:B", "Sleipnir", 0, 500, "peer_log")
        groups = assign_dup_groups(store, {1: "p:A", 2: "p:B", 3: "p:C"}, hulls, 2)
        dup = list(store.column("dup_group"))
        self.assertEqual(dup[0], dup[1])
        self.assertEqual(dup[2], dup[3])
        self.assertTrue(dup[4] == dup[5] == dup[6] >= 0)
        self.assertEqual(dup[7], -1)
        self.assertEqual(self.ends(store)[3], ("p:A", "p:B"))
        for row in (4, 5, 6):  # B's own log names the target, nobody names the Nighthawk
            self.assertEqual(self.ends(store)[row], ("s:2:hostile_act:Nighthawk", "p:B"))
        self.assertEqual(groups, 3)

    def ends(self, store):
        return [
            (store.actors[src]["key"], store.actors[tgt]["key"])
            for src, tgt in zip(store.column("src"), store.column("tgt"))
        ]

    def tackle(self, *rows, hulls=(), overrides=None, names=None):
        """rows: (t, src key, tgt key, log id). Returns the store and each row's dup group."""
        names = names or {1: "p:A", 2: "p:B", 3: "p:C"}
        kinds = {"s": "ship_only", "st": "structure", "p": "pilot"}
        actors = []
        for key in {key for row in rows for key in row[1:3]}:
            prefix, *_, label = key.split(":")
            ship = label if prefix == "s" else None
            actors.append({"key": key, "kind": kinds[prefix], "ship": ship, "raw": label})
        store = fight_store(
            [
                (t, Kind.SCRAM, src, tgt, None, 0, 0 if names[log_id] in (src, tgt) else Flag.OBSERVED, log_id)
                for t, src, tgt, log_id in rows
            ],
            actors,
        )
        timeline = HullTimeline()
        for key, ship in hulls:
            timeline.add(key, ship, 0, 1000, "peer_log")
        assign_dup_groups(store, names, timeline, 2, overrides)
        return store, list(store.column("dup_group"))

    def test_lines_of_one_log_are_never_one_event(self):
        muninn, sleipnir = "s:1:observed:Muninn", "s:1:observed:Sleipnir"
        store, dup = self.tackle(
            (100, muninn, sleipnir, 1),
            (100, muninn, sleipnir, 1),
            (101, "s:2:observed:Muninn", "s:2:observed:Sleipnir", 2),
            (101, "s:3:observed:Loki", "s:3:observed:Sleipnir", 3),  # another ship
            (103, "s:3:observed:Muninn", "s:3:observed:Sleipnir", 3),  # too late for either
        )
        self.assertEqual(dup, [0, -1, 0, -1, -1])
        # The copies share one label, so that the event has one name whichever log is active.
        self.assertEqual(self.ends(store)[0], self.ends(store)[2])

    def test_a_ship_label_fits_only_a_pilot_in_that_hull(self):
        onlooker = (100, "s:3:observed:Muninn", "s:3:observed:Sleipnir", 3)
        for hulls, fits in (
            ([("p:F", "Muninn"), ("p:B", "Sleipnir")], True),
            ([("p:F", "Muninn")], True),  # nobody knows what B flew
            ([("p:F", "Loki")], False),
            ([("p:B", "Loki")], False),
        ):
            store, dup = self.tackle((100, "p:F", "p:B", 2), onlooker, hulls=hulls)
            self.assertEqual(dup, [0, 0] if fits else [-1, -1], hulls)
            self.assertEqual(self.ends(store)[1], ("p:F", "p:B") if fits else onlooker[1:3], hulls)
        self.assertEqual(self.tackle((100, "st:Fort", "p:B", 2), onlooker)[1], [-1, -1])

    def test_somebody_who_watched_is_neither_end(self):
        # A's own log would say "you": the Muninn he saw is another one.
        seen_by_a = (100, "s:1:observed:Muninn", "s:1:observed:Sleipnir", 1)
        hulls = [("p:A", "Muninn"), ("p:B", "Sleipnir")]
        self.assertEqual(self.tackle((100, "p:A", "p:B", 2), seen_by_a, hulls=hulls)[1], [-1, -1])
        self.assertEqual(self.tackle((100, "p:F", "p:B", 2), seen_by_a, hulls=hulls)[1], [0, 0])

    def test_two_friends_do_not_scram_each_other(self):
        """A scrams a Muninn and a Muninn scrams B. Their own logs don't tell what A and B flew."""
        rows = (100, "p:A", "s:1:hostile_act:Muninn", 1), (100, "s:2:hostile_act:Muninn", "p:B", 2)
        self.assertEqual(self.tackle(*rows)[1], [-1, -1])
        self.assertEqual(self.tackle(*rows, hulls=[("p:A", "Loki"), ("p:B", "Loki")])[1], [-1, -1])
        # A and B shot nobody in common, so with fitting hulls they may well be the two ends.
        self.assertEqual(self.tackle(*rows, hulls=[("p:A", "Muninn"), ("p:B", "Muninn")])[1], [0, 0])

    def test_two_friends_do_not_neut_each_other(self):
        """The same with neuts of one size. Reps between A and B need no known hull: friends rep each other."""
        self.actors.append({"key": "s:1:hostile_act:Nighthawk", "kind": "ship_only", "ship": "Nighthawk"})
        for kind, hulls, matched in (
            (Kind.NEUT, {}, False),
            (Kind.NEUT, {"p:A": "Nighthawk"}, True),
            (Kind.NEUT, {"p:B": "Nighthawk"}, True),
            (Kind.NEUT, {"p:A": "Nighthawk", "p:B": "Loki"}, False),
            (Kind.REP_SHIELD, {}, True),
        ):
            rows = [
                (100, kind, "p:A", "s:1:hostile_act:Nighthawk", "Module", 600, 0, 1),
                (100, kind, "s:2:hostile_act:Nighthawk", "p:B", "Module", 600, 0, 2),
            ]
            store, timeline = fight_store(rows, self.actors), HullTimeline()
            for key, ship in hulls.items():
                timeline.add(key, ship, 0, 500, "peer_log")
            assign_dup_groups(store, {1: "p:A", 2: "p:B"}, timeline, 2)
            self.assertEqual(list(store.column("dup_group")), [0, 0] if matched else [-1, -1], (kind, hulls))

    def reps(self, *rows, listeners, hulls=()):
        """rows: (t, src key, tgt key, log id), all of one amount. Returns each row's dup group."""
        loki = {"kind": "ship_only", "ship": "Loki", "raw": "Loki"}
        actors = [
            {"key": key, "kind": "pilot"} if key.startswith("p:") else {"key": key, **loki}
            for key in {key for row in rows for key in row[1:3]}
        ]
        store = fight_store(
            [(t, Kind.REP_SHIELD, src, tgt, "Booster", 250, 0, log_id) for t, src, tgt, log_id in rows], actors
        )
        timeline = HullTimeline()
        for key in hulls:
            timeline.add(key, "Loki", 0, 1000, "peer_log")
        assign_dup_groups(store, listeners, timeline, 2)
        return list(store.column("dup_group"))

    def test_every_session_of_a_pilot_is_searched(self):
        """A relogged: logs 1 and 3. B's log 2 shows a rep from each session, by name or as "boosted by Loki"."""
        for listeners in ({1: "p:A", 2: "p:B", 3: "p:A"}, {3: "p:A", 2: "p:B", 1: "p:A"}):
            for label in ("p:A", "s:2:friendly_act:Loki"):
                rows = (100, "p:A", "p:B", 1), (101, label, "p:B", 2), (200, "p:A", "p:B", 3), (200, label, "p:B", 2)
                dup = self.reps(*rows, listeners=listeners, hulls=["p:A"])
                self.assertEqual((dup[0], dup[2]), (dup[1], dup[3]), (listeners, label))
                self.assertEqual(sorted(dup), [0, 0, 1, 1], (listeners, label))

    def test_the_nearer_rep_is_the_partner_whoevers_log_comes_first(self):
        """A and C both fly a Loki and rep B, who sees one of the two reps."""
        rows = (100, "p:A", "p:B", 1), (102, "p:C", "p:B", 3), (102, "s:2:friendly_act:Loki", "p:B", 2)
        for order in ((1, 2, 3), (3, 2, 1)):
            names = {1: "p:A", 2: "p:B", 3: "p:C"}
            dup = self.reps(*rows, listeners={log_id: names[log_id] for log_id in order}, hulls=["p:A", "p:C"])
            self.assertEqual(dup, [-1, 0, 0], order)

    def test_two_sessions_of_a_pilot_never_show_one_event(self):
        listeners = {2: "p:B", 4: "p:B"}
        rows = (100, "p:B", "s:2:friendly_act:Loki", 2), (101, "s:4:friendly_act:Loki", "p:B", 4)
        self.assertEqual(self.reps(*rows, listeners=listeners, hulls=["p:B"]), [-1, -1])
        rows = (100, "p:F", "p:B", 2), (101, "p:F", "p:B", 4), (101, "p:F", "p:B", 3)
        self.assertEqual(self.tackle(*rows, names={2: "p:B", 4: "p:B", 3: "p:C"})[1], [-1, 0, 0])

    def test_one_log_with_two_kinds_of_labels(self):
        """C switched overview profiles: one line names an end, the other shows only ships. Still two scrams."""
        rows = (100, "p:F", "s:3:observed:Sleipnir", 3), (100, "s:3:observed:Muninn", "s:3:observed:Sleipnir", 3)
        self.assertEqual(self.tackle(*rows, hulls=[("p:F", "Muninn")])[1], [-1, -1])

    def test_the_nearer_scram_is_the_partner(self):
        labels = "s:3:observed:Muninn", "s:3:observed:Sleipnir"
        hulls = [("p:F", "Muninn"), ("p:B", "Sleipnir")]
        rows = [(100, "p:F", "p:B", 2), (102, "p:F", "p:B", 2), (102, *labels, 3)]
        self.assertEqual(self.tackle(*rows, hulls=hulls)[1], [-1, 0, 0])

    def test_a_curators_choice_names_every_copy_that_no_log_names(self):
        chosen = {"key": "p:X", "kind": "pilot", "name": "X"}
        store, dup = self.tackle(
            (100, "p:F", "p:B", 2),
            (100, "s:3:observed:Muninn", "s:3:observed:Sleipnir", 3),
            (200, "s:2:hostile_act:Muninn", "p:B", 2),
            (200, "s:3:observed:Muninn", "s:3:observed:Sleipnir", 3),
            (300, "s:3:observed:Muninn", "s:3:observed:Sleipnir", 3),
            overrides={"s:3:observed:Muninn": chosen},
            hulls=[("p:F", "Muninn")],
        )
        self.assertEqual(dup, [0, 0, 1, 1, -1])
        self.assertEqual(self.ends(store)[:2], [("p:F", "p:B")] * 2)
        self.assertEqual(self.ends(store)[2:4], [("p:X", "p:B")] * 2)
        self.assertEqual(self.ends(store)[4][0], "s:3:observed:Muninn")  # left to attribution

    def test_a_row_left_over_makes_the_others_move_up(self):
        self.assertEqual(_pair_up([]), [])
        self.assertEqual(_pair_up([[], [(1, 7)]]), [None, 7])
        self.assertEqual(_pair_up([[(0, 1), (1, 0)], [(0, 1)]]), [0, 1])
        # Each row is closest to the event of the next one; the last row has only a taken one.
        self.assertEqual(_pair_up([[(0, 1), (1, 0)], [(0, 2), (1, 1)], [(1, 2)]]), [0, 1, 2])
        self.assertEqual(_pair_up([[(0, 0)], [(0, 0)], [(0, 0)]]), [0, None, None])
        # A run too long to move gives up one row, not the time.
        run = [[(0, i + 1), (1, i)] for i in range(3 * MAX_SWAPS)] + [[(1, 3 * MAX_SWAPS)]]
        self.assertEqual(_pair_up(run), [*range(1, 3 * MAX_SWAPS + 1), None])


class HullsTest(TestCase):
    def test_timeline(self):
        hulls = HullTimeline()
        hulls.add("p:A", "Porpoise", 0, 100, "peer_log")
        hulls.add("p:A", "Sleipnir", 3000, 4000, "peer_log")
        hulls.add("p:A", "Sleipnir", 4500, 4500, "killmail")
        hulls.add("p:A", "", 1, 1, "peer_log")
        self.assertEqual(hulls.at("p:A", 50), "Porpoise")
        self.assertEqual(hulls.at("p:A", 4200), "Sleipnir")  # bracketed by the same ship
        self.assertEqual(hulls.at("p:A", 550), "Porpoise")  # nearest observation within 15 min
        self.assertEqual(hulls.at("p:A", 2800), "Sleipnir")
        self.assertIsNone(hulls.at("p:A", 1500))  # nothing close, and two different ships
        self.assertIsNone(hulls.at("p:X", 1))
        self.assertTrue(hulls.compatible("p:X", "Loki", 1))
        self.assertTrue(hulls.compatible("p:A", None, 1))
        self.assertFalse(hulls.compatible("p:A", "Loki", 50))
        self.assertTrue(hulls.flew("p:A", "Porpoise"))
        self.assertEqual([o.ship for o in hulls.intervals("p:A")], ["Porpoise", "Sleipnir"])
        self.assertEqual(hulls.intervals("p:A")[1].last, 4500)
        self.assertIn("p:A", hulls.keys())
        # One log saw him in a Loki before and after another saw his pod.
        pod = HullTimeline()
        pod.add("p:C", "Loki", 0, 600, "peer_log")
        pod.add("p:C", "Capsule", 126, 130, "peer_log")
        self.assertEqual([pod.at("p:C", t) for t in (125, 128, 131, 600, 900)], ["Loki", "Capsule"] + 3 * ["Loki"])
        single = HullTimeline()
        single.add("p:B", "Loki", 100, 100, "killmail")
        self.assertEqual(single.at("p:B", 99999), "Loki")


class SidesTest(TestCase):
    def parties(self):
        return {
            "p:us1": Party("p:us1", corp_ticker="US", aa_owned=True),
            "p:us2": Party("p:us2", corp_ticker="US"),
            "p:ally": Party("p:ally", corp_ticker="ALLY"),
            "p:foe1": Party("p:foe1", corp_ticker="FOE", alliance_id=7),
            "p:foe2": Party("p:foe2", corp_ticker="FOE2", alliance_id=7),
            "p:third": Party("p:third", corp_ticker="TRD"),
            "p:quiet": Party("p:quiet", corp_ticker="QT"),
        }

    def test_aoe_is_not_evidence_and_hostiles_group_by_alliance(self):
        hostile = Counter({("p:us1", "p:foe1"): 10, ("p:foe2", "p:us2"): 5})
        aoe = Counter({("p:us1", "p:ally"): 30, ("p:ally", "p:us1"): 30, ("p:us1", "p:quiet"): 9})
        result = guess_sides(self.parties(), hostile, Counter(), aoe, [], [], set())
        self.assertEqual(result.side_of("p:us2"), 0)
        self.assertEqual(result.side_of("p:foe1"), 1)
        self.assertEqual(result.side_of("p:foe2"), 1)
        self.assertIsNone(result.side_of("p:ally"))
        self.assertEqual(result.hints[result.group_of["p:ally"]], "aoe_mutual_only")
        self.assertNotIn(result.group_of["p:quiet"], result.hints)

    def test_reps_fleet_killmails_and_third_parties(self):
        friendly = Counter({("p:ally", "p:us1"): 3})
        hostile = Counter({("p:us1", "p:foe1"): 10})
        killmails = [
            KillmailEvidence("p:ally", [("p:foe1", 0.9, False), ("p:us1", 0.1, True)]),
            KillmailEvidence("p:third", [("p:foe1", 0.5, False), ("p:us1", 0.5, False)]),
            KillmailEvidence("p:foe1", [("p:third", 1.0, False)]),
            KillmailEvidence("p:foe2", [("p:third", 1.0, False)]),
        ]
        result = guess_sides(self.parties(), hostile, friendly, Counter(), [("p:us1", "p:quiet")], killmails, set())
        self.assertEqual(result.side_of("p:ally"), 0)
        self.assertEqual(result.side_of("p:quiet"), 0)
        self.assertEqual(result.side_of("p:foe1"), 1)
        self.assertNotIn(result.side_of("p:third"), (None, 0, 1))

    def test_seeds_pins_and_low_confidence(self):
        parties = self.parties()
        parties["p:ally"] = Party("p:ally", corp_id=55)
        hostile = Counter({("p:us1", "p:foe1"): 2, ("p:us1", "p:third"): 2, ("p:ally", "p:third"): 2})
        friendly = Counter({("p:third", "p:us1"): 2})
        result = guess_sides(parties, hostile, friendly, Counter(), [], [], {"c:55"}, pinned={"p:quiet": 1})
        self.assertEqual(result.side_of("p:ally"), 0)
        self.assertEqual(result.side_of("p:quiet"), 1)
        self.assertIsNone(result.side_of("p:foe1"))  # too little evidence
        self.assertIsNone(result.side_of("p:nobody"))

    def test_without_seeds_the_busiest_group_anchors_side_one(self):
        parties = {key: party for key, party in self.parties().items() if key != "p:us1"}
        hostile = Counter({("p:us2", "p:foe1"): 10, ("p:foe2", "p:us2"): 6, ("p:ally", "p:foe1"): 4})
        friendly = Counter({("p:ally", "p:us2"): 3})
        result = guess_sides(parties, hostile, friendly, Counter(), [], [], set())
        self.assertEqual(result.friendly_groups, set())
        self.assertEqual(result.side_of("p:foe1"), result.side_of("p:foe2"))
        self.assertEqual(result.side_of("p:us2"), result.side_of("p:ally"))
        self.assertNotEqual(result.side_of("p:us2"), result.side_of("p:foe1"))
        self.assertEqual({result.side_of("p:us2"), result.side_of("p:foe1")}, {1, 2})
        self.assertIsNone(result.side_of("p:quiet"))
        empty = guess_sides(parties, Counter({("p:us2", "p:foe1"): 2}), Counter(), Counter(), [], [], set())
        self.assertEqual(empty.side_of_group, {})

    def test_collect_interactions_counts_dup_groups_once(self):
        actors = [{"key": "p:A"}, {"key": "p:B"}, {"key": "n:Rat"}]
        rows = [
            (1, Kind.DAMAGE, "p:A", "p:B", "Gun", 1, 0, 1),
            (1, Kind.DAMAGE, "p:A", "p:B", "Gun", 1, 0, 2),
            (2, Kind.DAMAGE, "p:A", "p:B", "Bomb", 1, Flag.AOE, 1),
            (3, Kind.REP_ARMOR, "p:B", "p:A", "Rep", 1, 0, 1),
            (4, Kind.DAMAGE, "p:A", "n:Rat", "Gun", 1, 0, 1),
            (5, Kind.MISS, "p:A", "p:B", "Gun", 0, 0, 1),
        ]
        store = fight_store(rows, actors)
        store.column("dup_group")[0] = store.column("dup_group")[1] = 0
        hostile, friendly, aoe = collect_interactions(store, {"p:A", "p:B"})
        self.assertEqual(hostile[("p:A", "p:B")], 1)
        self.assertEqual(friendly[("p:B", "p:A")], 1)
        self.assertEqual(aoe[("p:A", "p:B")], 1)


class AttributionTest(TestCase):
    def test_elimination_and_override(self):
        hulls = HullTimeline()
        hulls.add("p:logged", "Loki", 0, 1000, "peer_log")
        hulls.add("p:other", "Loki", 0, 1000, "killmail")
        hulls.add("p:enemy", "Loki", 0, 1000, "peer_log")
        side_of = {"p:me": 0, "p:logged": 0, "p:other": 0, "p:enemy": 1}
        actors = [
            ShipOnlyActor("s:1:friendly_act:Loki", 1, FRIENDLY_ACT, "Loki", [100, 200], "p:me"),
            ShipOnlyActor("s:1:hostile_act:Loki", 1, HOSTILE_ACT, "Loki", [100], "p:me"),
            ShipOnlyActor("s:1:observed:Loki", 1, "observed", "Loki", [100], "p:me"),
            ShipOnlyActor("s:1:friendly_act:Pinned", 1, FRIENDLY_ACT, "Loki", [100], "p:me"),
        ]
        result = attribute(
            actors,
            side_of,
            {"p:me", "p:logged", "p:other", "p:enemy"},
            hulls,
            {"p:logged": [(0, 1000)]},
            {"s:1:friendly_act:Pinned": "p:me"},
        )
        self.assertEqual(result["s:1:friendly_act:Loki"], ("p:other", "elimination"))
        self.assertEqual(result["s:1:hostile_act:Loki"], ("p:enemy", "elimination"))
        self.assertNotIn("s:1:observed:Loki", result)
        self.assertEqual(result["s:1:friendly_act:Pinned"], ("p:me", "manual"))
        self.assertEqual(parse_ship_only_key("s:3:friendly_act:Loki [x]"), (3, "friendly_act", "Loki [x]"))
        self.assertIsNone(parse_ship_only_key("p:A"))
        self.assertIsNone(parse_ship_only_key("s:bad"))

    def test_a_pilot_is_ruled_out_only_while_a_session_was_logged(self):
        hulls = HullTimeline()
        for key in ("p:logged", "p:other"):
            hulls.add(key, "Loki", 0, 1000, "peer_log")
        windows = {"p:logged": [(0, 100), (300, 1000)]}
        for times, sender in (([50, 400], "p:other"), ([50, 200], None), ([150, 200], None)):
            actor = ShipOnlyActor("s:1:friendly_act:Loki", 1, FRIENDLY_ACT, "Loki", times, "p:me")
            result = attribute(
                [actor], dict.fromkeys(("p:me", "p:logged", "p:other"), 0), set(hulls.keys()), hulls, windows
            )
            self.assertEqual(result.get(actor.key), sender and (sender, "elimination"), times)


class AggregateTest(TestCase):
    def setUp(self):
        self.actors = [
            {"key": "p:us", "kind": "pilot"},
            {"key": "p:mate", "kind": "pilot"},
            {"key": "p:foe", "kind": "pilot"},
            {"key": "s:1:friendly_act:Loki", "kind": "ship_only", "ship": "Loki"},
            {"key": "c:X:HAM", "kind": "charge"},
            {"key": "n:Rat", "kind": "npc"},
            {"key": "d:X:Hobgoblin II", "kind": "drone"},
        ]
        rows = [
            (100, Kind.DAMAGE, "p:us", "p:foe", "Gun", 500, Flag.CAN_MISS, 1),
            (101, Kind.MISS, "p:us", "p:foe", "Gun", 0, Flag.CAN_MISS, 1),
            (102, Kind.DAMAGE, "p:foe", "p:us", "HAM", 300, 0, 1),
            (103, Kind.DAMAGE, "p:us", "p:mate", "Bomb", 30, Flag.AOE, 1),
            (104, Kind.REP_SHIELD, "s:1:friendly_act:Loki", "p:us", "Booster", 250, 0, 1),
            (105, Kind.CAP, "p:mate", "p:us", "Cap", 100, 0, 2),
            (106, Kind.NEUT, "p:foe", "p:us", "Neut", 60, 0, 1),
            (107, Kind.NOS, "p:us", "p:foe", "Nos", 5, 0, 1),
            (108, Kind.JAM, "p:foe", "p:mate", "ECM", 0, 0, 2),
            (109, Kind.SCRAM, "p:us", "p:foe", None, 0, 0, 1),
            (110, Kind.DAMAGE, "p:us", "c:X:HAM", "Bomb", 900, Flag.NON_SHIP_TARGET, 1),
            (111, Kind.DAMAGE, "p:us", "n:Rat", "Gun", 10, 0, 1),
            (112, Kind.DAMAGE, "p:us", "p:foe", "Gun", 500, Flag.CAN_MISS, 2),
            (113, Kind.DAMAGE, "p:us", "d:X:Hobgoblin II", "Bomb", 40, Flag.NON_SHIP_TARGET, 1),
        ]
        self.store = fight_store(rows, self.actors)
        self.store.column("dup_group")[0] = self.store.column("dup_group")[12] = 0
        self.store.column("quality")[0] = self.store.column("quality")[12] = int(Quality.WRECKS)
        self.store.column("quality")[13] = int(Quality.HITS)  # the bomb on the drone
        self.participants = {
            "p:us": {"name": "Us", "kind": "pilot", "side": 10, "has_log": True},
            "p:mate": {"name": "Mate", "kind": "pilot", "side": 10, "has_log": True},
            "p:foe": {"name": "Foe", "kind": "pilot", "side": 20, "has_log": False},
            "s:1:friendly_act:Loki": {"name": "Unknown Loki", "kind": "ship_only", "side": 10, "alias": "p:mate"},
            "c:X:HAM": {"name": "HAM", "kind": "charge", "party": False},
            "n:Rat": {"name": "Rat", "kind": "npc", "party": False},
            "d:X:Hobgoblin II": {"name": "Hobgoblin II", "kind": "drone", "party": False},
            "__log:1": {"key": "p:us", "party": False},
        }

    def test_side_perspective(self):
        result = aggregate(
            self.store,
            self.participants,
            {1, 2},
            Perspective("side", "10"),
            10,
            kills=[{"victim_key": "p:foe", "time": 120}],
        )
        rows = {r["key"]: r for r in result["pilots"]}
        self.assertEqual(rows["p:us"]["damage_out"], 500)  # the duplicate counts once
        self.assertEqual(rows["p:us"]["hits"], 1)
        self.assertEqual(rows["p:us"]["misses"], 1)
        self.assertEqual(rows["p:us"]["hit_pct"], 50.0)
        self.assertEqual(rows["p:us"]["quality"], [0, 0, 0, 0, 0, 0, 1])
        self.assertEqual((rows["p:us"]["ff_out"], rows["p:us"]["ff_in"]), (30, 0))
        self.assertEqual((rows["p:mate"]["ff_in"], rows["p:mate"]["damage_in"]), (30, 0))
        self.assertEqual(rows["p:us"]["missile_out"], 900)
        self.assertEqual(rows["p:us"]["non_ship_out"], 40)
        self.assertEqual(rows["p:mate"]["rep_out"]["shield"], 250)  # the Loki was Mate
        self.assertEqual(rows["p:us"]["cap_in"], 100)
        self.assertEqual(rows["p:us"]["neut_in"], 60)
        self.assertEqual(rows["p:mate"]["jam_in"], 1)
        self.assertEqual(rows["p:us"]["tackle_out"], 1)
        self.assertEqual(rows["p:foe"]["states"]["default"], "partial")
        self.assertEqual(rows["p:us"]["states"]["default"], "complete")
        self.assertEqual(rows["p:mate"]["states"]["hit_pct"], "na")
        self.assertEqual(sum(result["series"]["damage_out"]), 500)
        self.assertEqual(sum(result["series"]["damage_in"]), 300)
        self.assertEqual(sum(result["series"]["friendly_fire"]), 30)
        self.assertEqual(sum(result["series"]["missile_out"]), 900)
        target = next(t for t in result["targets"] if t["key"] == "p:foe")
        self.assertTrue(target["died"])
        self.assertEqual(result["totals"]["10"]["damage_out"], 500)
        self.assertNotIn("n:Rat", rows)

    def test_non_ships_logs_and_perspectives(self):
        with_non = aggregate(
            self.store, self.participants, {1, 2}, Perspective("side", "10"), 10, include_non_ships=True
        )
        # The drone counts as damage dealt; the missile never does, and keeps its own figure.
        us = {r["key"]: r for r in with_non["pilots"]}["p:us"]
        self.assertEqual((us["damage_out"], us["missile_out"], us["non_ship_out"]), (540, 900, 0))
        self.assertEqual(sum(with_non["series"]["damage_out"]), 540)
        self.assertEqual(sum(with_non["series"]["missile_out"]), 900)
        # Seen from the other side, our hits on missiles are nobody's damage out or in.
        foe_view = aggregate(self.store, self.participants, {1, 2}, Perspective("side", "20"), 10)
        self.assertEqual(sum(foe_view["series"]["missile_out"]), 0)
        self.assertEqual(sum(foe_view["series"]["damage_in"]), 500)
        only_two = aggregate(self.store, self.participants, {2}, Perspective("pilot", "p:us"), 5)
        self.assertEqual(sum(only_two["series"]["damage_out"]), 500)
        log_view = aggregate(self.store, self.participants, {1, 2}, Perspective("log", "1"), 10)
        self.assertEqual(sum(log_view["series"]["damage_out"]), 500)
        empty = aggregate(self.store, self.participants, set(), Perspective.parse(None, "10"), 10)
        self.assertEqual(empty["labels"], [])
        self.assertEqual(str(Perspective.parse("bogus", "3")), "side:3")

    def test_time_window(self):
        result = aggregate(self.store, self.participants, {1, 2}, Perspective("side", "10"), 10, window=(101, 111))
        us = {r["key"]: r for r in result["pilots"]}["p:us"]
        self.assertEqual((us["damage_out"], us["hits"], us["misses"]), (0, 0, 1))
        self.assertEqual((us["ff_out"], us["missile_out"], us["non_ship_out"], us["damage_in"]), (30, 900, 0, 300))
        self.assertEqual(result["series"]["missile_out"], [0, 900])
        self.assertEqual((result["start"], result["end"], result["window"]), (101, 111, [101, 111]))
        self.assertEqual(result["labels"], [100, 110])  # the whole window, quiet buckets included
        # A hit counts when any log's copy of it falls inside the window.
        late = aggregate(self.store, self.participants, {1, 2}, Perspective("side", "10"), 10, window=(106, 112))
        self.assertEqual({r["key"]: r for r in late["pilots"]}["p:us"]["damage_out"], 500)
        breakdown = pilot_breakdown(self.store, self.participants, {1, 2}, "p:us", window=(101, 111))
        weapons = {w["name"]: w for w in breakdown["weapons"]}
        self.assertEqual((weapons["Gun"]["damage"], weapons["Gun"]["misses"], weapons["Gun"]["other"]), (0, 1, 10))
        self.assertEqual((weapons["Bomb"]["ff"], weapons["Bomb"]["missile"], weapons["Bomb"]["non_ship"]), (30, 900, 0))
        self.assertEqual(breakdown["damaged_by"], [{"name": "Foe", "value": 300}])

    def test_drilldown_and_breakdown(self):
        dd = drilldown(self.store, self.participants, {1, 2}, 100, 112, key="p:us", limit=3, log_names={1: "us"})
        self.assertEqual(dd["total"], 11)
        self.assertEqual(len(dd["events"]), 3)
        self.assertEqual(dd["events"][0]["log"], "us")
        kinds = drilldown(self.store, self.participants, {1}, 0, 999, kinds={int(Kind.REP_SHIELD)})
        self.assertEqual(kinds["events"][0]["src"], "Mate")
        breakdown = pilot_breakdown(self.store, self.participants, {1, 2}, "p:us")
        weapons = {w["name"]: w for w in breakdown["weapons"]}
        # Same rules as the table: the duplicate counts once, friendly fire, the missile,
        # the drone and the NPC sit beside the damage instead of in it.
        self.assertEqual(breakdown["weapons"][0]["name"], "Gun")
        self.assertEqual(
            {k: weapons["Gun"][k] for k in ("damage", "hits", "misses", "ff", "missile", "non_ship", "other")},
            {"damage": 500, "hits": 1, "misses": 1, "ff": 0, "missile": 0, "non_ship": 0, "other": 10},
        )
        self.assertEqual(
            {k: weapons["Bomb"][k] for k in ("damage", "ff", "missile", "non_ship")},
            {"damage": 0, "ff": 30, "missile": 900, "non_ship": 40},
        )
        self.assertEqual(weapons["Gun"]["quality"], [0, 0, 0, 0, 0, 0, 1])
        self.assertEqual(breakdown["targets"], [{"name": "Foe", "value": 500}])
        # Counting drones and structures moves the drone into the damage, never the missile.
        with_non = pilot_breakdown(self.store, self.participants, {1, 2}, "p:us", include_non_ships=True)
        bomb = {w["name"]: w for w in with_non["weapons"]}["Bomb"]
        self.assertEqual((bomb["damage"], bomb["missile"], bomb["non_ship"]), (40, 900, 0))
        self.assertEqual(bomb["quality"], [0] * 7)  # it can't miss, so how well it hit says nothing
        self.assertEqual(with_non["targets"], [{"name": "Foe", "value": 500}, {"name": "Hobgoblin II", "value": 40}])
        log_two = pilot_breakdown(self.store, self.participants, {1, 2}, "p:us", only_log=2)
        self.assertEqual([(w["name"], w["damage"]) for w in log_two["weapons"]], [("Gun", 500)])
        self.assertEqual(breakdown["repped_by"][0]["name"], "Mate")
        self.assertTrue(breakdown["ewar_by"])
        self.assertEqual(breakdown["damaged_by"][0]["name"], "Foe")

    def test_drilldown_from_a_perspective(self):
        self.participants["__log:2"] = {"key": "p:us", "party": False}

        def times(perspective, logs=frozenset({1, 2}), **kwargs):
            found = drilldown(self.store, self.participants, logs, 0, 999, perspective=perspective, **kwargs)
            self.assertEqual(found["total"], len(found["events"]))
            return [e["t"] for e in found["events"]]

        self.assertEqual(times(Perspective("side", "20")), [100, 101, 102, 106, 107, 108, 109])
        # The unknown Loki was Mate.
        self.assertEqual(times(Perspective("pilot", "p:mate")), [103, 104, 105, 108])
        self.assertEqual(times(Perspective("pilot", "p:mate"), logs={1}), [103, 104])
        # A log lists its own copy of an event, and not what its listener only watched.
        self.assertEqual(times(Perspective("log", "2")), [105, 112])
        self.assertEqual(times(Perspective("log", "2"), logs={1}), [])
        # Nobody, as in the chart.
        for nobody in (Perspective("log", "3"), Perspective("log", "x"), Perspective("side", "None")):
            self.assertEqual(times(nobody), [])
        # A pilot's own list doesn't depend on it.
        self.assertEqual(times(Perspective("log", "2"), key="p:foe"), times(None, key="p:foe"))

    def test_drilldown_lists_an_event_in_the_bucket_of_its_first_copy(self):
        """The shot at 100 is at 112 in the other log. The timeline counts it once, so only one bucket lists it."""

        def times(logs, start, end, **kwargs):
            return [e["t"] for e in drilldown(self.store, self.participants, logs, start, end, **kwargs)["events"]]

        self.assertEqual(times({1, 2}, 110, 119), [110, 111, 113])
        self.assertEqual(times({1, 2}, 100, 100), [100])
        self.assertEqual(times({2}, 110, 119), [112])
        # In a window without the first copy the other one counts.
        self.assertEqual(times({1, 2}, 110, 119, window=(106, 112)), [110, 111, 112])

    def test_damage_from_the_own_side_is_a_figure_of_its_own(self):
        result = aggregate(self.store, self.participants, {1, 2}, Perspective("pilot", "p:mate"), 10)
        # Seen from Mate it came in, seen from Us it went out. The chart has one line for both.
        self.assertEqual([sum(result["series"][name]) for name in ("friendly_fire", "ff_out", "ff_in")], [30, 0, 30])
        self.assertEqual(sum(result["series"]["damage_in"]), 0)
        us = aggregate(self.store, self.participants, {1, 2}, Perspective("pilot", "p:us"), 10)
        self.assertEqual([sum(us["series"][name]) for name in ("friendly_fire", "ff_out", "ff_in")], [30, 30, 0])
        targets = {t["key"]: t for t in result["targets"]}
        mate = targets["p:mate"]
        self.assertEqual((mate["damage"], mate["ff"], mate["shooters"], mate["first_hit"]), (0, 30, 0, 103))
        self.assertEqual((targets["p:foe"]["damage"], targets["p:foe"]["ff"]), (500, 0))
        self.assertEqual([t["key"] for t in result["targets"]], ["p:foe", "p:us", "p:mate"])
        breakdown = pilot_breakdown(self.store, self.participants, {1, 2}, "p:mate")
        self.assertEqual((breakdown["damaged_by"], breakdown["ff_by"]), ([], [{"name": "Us", "value": 30}]))
        self.assertEqual(pilot_breakdown(self.store, self.participants, {1, 2}, "p:us")["ff_by"], [])


class TargetsTest(TestCase):
    """When a target's row begins and ends, and what it counts."""

    HITS = (110, 150)

    def setUp(self):
        actors = [{"key": key, "kind": "pilot"} for key in ("p:us", "p:mate", "p:foe")]
        rows = [(t, Kind.DAMAGE, "p:us", "p:foe", "Gun", 100, 0, 1) for t in self.HITS]
        rows += [(t, Kind.REP_ARMOR, "p:mate", "p:foe", "Rep", 1, 0, 1) for t in (105, 110, 130, 150, 160, 300)]
        rows += [(t, Kind.DAMAGE, "p:foe", "p:us", "Gun", 10, 0, 1) for t in (100, 400)]
        self.store = fight_store(sorted(rows, key=lambda row: row[0]), actors)
        self.participants = {
            "p:us": {"name": "Us", "kind": "pilot", "side": 10},
            "p:mate": {"name": "Mate", "kind": "pilot", "side": 20},
            "p:foe": {"name": "Foe", "kind": "pilot", "side": 20},
        }

    def foe(self, *kills: tuple[int, str], window=None) -> tuple:
        """The row of the target after these kills: (first hit, end, died, reps)."""
        lost = [{"victim_key": "p:foe", "time": when, "role": role} for when, role in kills]
        result = aggregate(self.store, self.participants, {1}, Perspective("side", "10"), 10, kills=lost, window=window)
        row = next(t for t in result["targets"] if t["key"] == "p:foe")
        self.assertEqual(row["seconds"], row["end"] - row["first_hit"])
        return row["first_hit"], row["end"], row["died"], row["reps"]

    def test_a_survivor_gets_reps_until_the_last_hit(self):
        self.assertEqual(self.foe(), (110, 150, False, 3))

    def test_a_loss_ends_the_row(self):
        self.assertEqual(self.foe((155, "core")), (110, 155, True, 3))
        self.assertEqual(self.foe((200, "core")), (110, 200, True, 4))
        # The first one after the first hit counts, whatever the order.
        self.assertEqual(self.foe((390, "core"), (200, "core"), (50, "core")), (110, 200, True, 4))

    def test_a_loss_from_before_the_first_hit_is_another_ship(self):
        self.assertEqual(self.foe((107, "core")), (110, 150, False, 3))
        # But the clocks of the players and of the server differ a little.
        self.assertEqual(self.foe((108, "core")), (110, 110, True, 1))

    def test_a_related_loss_after_the_fight_does_not_count(self):
        self.assertEqual(self.foe((1120, "related")), (110, 150, False, 3))
        self.assertEqual(self.foe((390, "related")), (110, 390, True, 5))
        # A core kill is part of the fight, also just after the last line of the logs.
        self.assertEqual(self.foe((410, "core")), (110, 410, True, 5))

    def test_a_loss_outside_the_selected_window_does_not_count(self):
        self.assertEqual(self.foe((200, "core"), window=(100, 160)), (110, 150, False, 3))
        self.assertEqual(self.foe((155, "core"), window=(100, 160)), (110, 155, True, 3))
        self.assertEqual(self.foe((155, "core"), window=(120, 152)), (150, 150, False, 1))

    def test_hits_by_the_own_side_set_the_times_of_those_nobody_else_hit(self):
        self.participants["p:us"]["side"] = 20  # one of their own
        self.assertEqual(self.foe((155, "core")), (110, 155, True, 3))
        self.participants["p:us"]["side"] = 10
        self.participants["p:mate"]["side"] = 10
        for t in (102, 170):
            self.store.append(
                t=t,
                kind=int(Kind.DAMAGE),
                src=self.store.actor_id({"key": "p:foe2", "kind": "pilot"}),
                tgt=self.store.actor_id({"key": "p:foe", "kind": "pilot"}),
                module=0,
                amount=7,
                quality=3,
                flags=0,
                line_no=t,
                log_id=1,
                dup_group=-1,
            )
        self.participants["p:foe2"] = {"name": "Foe 2", "kind": "pilot", "side": 20}
        self.assertEqual(self.foe(), (110, 150, False, 3))


def _traced() -> bool:
    """Coverage or a debugger slows Python code 2-3x."""
    try:
        import coverage
    except ImportError:
        return sys.gettrace() is not None
    return coverage.Coverage.current() is not None or sys.gettrace() is not None


class PerformanceTest(TestCase):
    """Technical plan §5.5: 250k events, 45 of 50 logs active, well under 2 s.

    The limits are tripled under coverage. The timing that M4 is judged on is
    e2e/perf_e2e.py, through the HTTP API of the dev stack.
    """

    def test_250k_events(self):
        slack = 3.0 if _traced() else 1.0
        random.seed(7)
        actors = [{"key": f"p:{i}", "kind": "pilot"} for i in range(300)]
        participants = {
            a["key"]: {"name": a["key"], "kind": "pilot", "side": i % 3, "has_log": i < 50}
            for i, a in enumerate(actors)
        }
        store = EventStore(FIGHT_COLUMNS, actors, ["Gun", "Bomb", "Rep"])
        kinds = [0, 0, 0, 0, 1, 2, 3, 6, 8, 9]
        for i in range(250_000):
            store.append(
                t=1000 + i // 140,
                kind=random.choice(kinds),
                src=random.randrange(300),
                tgt=random.randrange(300),
                module=random.randrange(3),
                amount=random.randrange(1, 3000),
                quality=3,
                flags=random.choice((0, 0, 0, 1, 16)),
                line_no=i,
                log_id=random.randrange(50),
                dup_group=(i // 2) if random.random() < 0.3 else -1,
            )
        start = time.perf_counter()
        result = aggregate(store, participants, set(range(5, 50)), Perspective("side", "0"), 10)
        elapsed = time.perf_counter() - start
        self.assertTrue(result["pilots"])
        self.assertLess(elapsed, 2.0 * slack, f"aggregation took {elapsed:.2f}s")
        blob = store.encode()
        start = time.perf_counter()
        EventStore.decode(blob)
        self.assertLess(time.perf_counter() - start, 1.0 * slack)
