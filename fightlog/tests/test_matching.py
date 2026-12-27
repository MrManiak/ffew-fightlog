"""One event in several logs: it counts once, and goes to the pilot who did it."""

import random
from collections import Counter
from dataclasses import dataclass
from datetime import datetime
from datetime import timezone as dt_timezone
from itertools import permutations, product
from unittest import mock

from django.core.cache import cache
from django.test import TestCase
from django.urls import reverse

from fightlog.models import CombatLog, Fight, Participant
from fightlog.services import ingest
from fightlog.services.analysis import clear_lru
from fightlog.services.rebuild import rebuild_fight

from .test_parser import HEADER, NEUT
from .utils import ALL_PERMS, FIVE_LOGS, FakeEsi, fleet_owner, ingest_fixture, make_user, offline

START = int(datetime(2026, 10, 25, 20, 0, tzinfo=dt_timezone.utc).timestamp())
NAMED, SHIP = "Basilisk [Pilot]", "Basilisk"  # what a pilot's overview label shows of others
BOOSTER, GUN = "Large Remote Shield Booster II", "425mm AutoCannon II"


@dataclass(eq=False)
class Pilot:
    name: str
    ship: str
    character_id: int | None = None  # None: did not upload
    corp: str = "FFEW"
    label: str = NAMED
    clock: int = 0  # seconds this pilot's PC is ahead


@dataclass(eq=False)
class Act:
    at: int
    kind: str  # hit, miss, rep, neut, scram
    src: Pilot
    tgt: Pilot
    amount: int = 0
    seen_by: tuple = ()

    def line(self, viewer: Pilot) -> str | None:
        if viewer not in (self.src, self.tgt, *self.seen_by):
            return None

        def who(pilot):
            if self.kind == "hit":
                return f"{pilot.name}[{pilot.corp}]({pilot.ship})"
            return f"{pilot.ship} [{pilot.name}]" if viewer.label == NAMED else pilot.ship

        other = who(self.tgt if viewer is self.src else self.src)
        if self.kind == "hit":
            text = f"{self.amount} {'to' if viewer is self.src else 'from'} {other} - {GUN} - Hits"
        elif self.kind == "miss":  # the only line that shows nothing but the name
            ends = (
                f"Your group of {GUN} misses {self.tgt.name}" if viewer is self.src else f"{self.src.name} misses you"
            )
            text = f"{ends} completely - {GUN}"
        elif self.kind == "rep":
            way = "to" if viewer is self.src else "by"
            text = f"{self.amount} remote shield boosted {way} {other} - {BOOSTER}"
        elif self.kind == "neut":
            color = "0xff7fffff" if viewer is self.src else "0xffe57f7f"
            text = NEUT.format(color=color, n=self.amount, label=other, module="Heavy Energy Neutralizer II")
        else:
            src = "you" if viewer is self.src else who(self.src)
            tgt = "you!" if viewer is self.tgt else who(self.tgt)
            text = f"Warp scramble attempt from {src} to {tgt}"
        when = datetime.fromtimestamp(START + self.at + viewer.clock, tz=dt_timezone.utc)
        return f"[ {when:%Y.%m.%d %H:%M:%S} ] (combat) {text}\n"


def gamelog(viewer: Pilot, acts: list[Act], login: int | None = None, logout: int = 2**31) -> tuple[str, bytes]:
    """The log of one session. ``login`` and ``logout``: seconds into the fight; by default it covers all of it."""
    header = HEADER.replace("Pilot Listener", viewer.name)
    session = datetime(2026, 10, 25, 19, 51, 45, tzinfo=dt_timezone.utc)
    if login is not None:
        acts = [act for act in acts if act.at >= login]
        before, session = session, datetime.fromtimestamp(START + login + viewer.clock, tz=dt_timezone.utc)
        header = header.replace(f"{before:%Y.%m.%d %H:%M:%S}", f"{session:%Y.%m.%d %H:%M:%S}")
    acts = sorted((act for act in acts if act.at < logout), key=lambda act: act.at)
    text = header + "".join(line for act in acts if (line := act.line(viewer)))
    return f"{session:%Y%m%d_%H%M%S}_{viewer.character_id}.txt", text.encode("utf-8")


class MatchingTestCase(TestCase):
    """Small fights against Pyro, written as the logs of the pilots who uploaded."""

    @classmethod
    def setUpTestData(cls):
        cls.user = make_user(
            "boss",
            [(95000001, "Alpha"), (95000002, "Bravo"), (95000003, "Cedar"), (95000004, "Delta"), (95000005, "Eagle")],
            permissions=ALL_PERMS,
        )

    def setUp(self):
        self.client.force_login(self.user)
        self.alpha = Pilot("Alpha", "Basilisk", 95000001)
        self.bravo = Pilot("Bravo", "Basilisk", 95000002)
        self.cedar = Pilot("Cedar", "Sleipnir", 95000003)
        self.delta = Pilot("Delta", "Sleipnir", 95000004)
        self.eagle = Pilot("Eagle", "Sleipnir", 95000005)
        self.foe = Pilot("Pyro", "Muninn", corp="PSQD")

    def skirmish(self, *pilots: Pilot, foes: tuple = ()) -> list[Act]:
        """Everybody trades shots with every enemy, so that hulls and sides are known."""
        shots = []
        for i, pilot in enumerate(pilots):
            for j, foe in enumerate(foes or (self.foe,)):
                for k in range(4):
                    shots.append(Act(k * 40 + i, "hit", pilot, foe, 100 + 7 * i + j))
                    shots.append(Act(k * 40 + i + 1, "hit", foe, pilot, 50 + 7 * i + j))
        return shots

    def fight(self, acts: list[Act], *uploaders: Pilot | tuple) -> Fight:
        """The fight after ``uploaders`` uploaded their logs, in that order. A tuple is one session: (pilot, login,
        logout), see ``gamelog``."""
        Fight.objects.all().delete()
        CombatLog.objects.all().delete()
        self.logs = {}
        with offline():
            for uploader in uploaders:
                pilot, *session = uploader if isinstance(uploader, tuple) else (uploader,)
                result = ingest.accept_upload(self.user, *gamelog(pilot, acts, *session))
                self.assertTrue(result.ok, result.message)
                ingest.process_log(result.log)
                self.logs[pilot.name] = result.log.pk
        return self.rebuild(Fight.objects.get())

    def rebuild(self, fight: Fight) -> Fight:
        cache.clear()
        clear_lru()
        with offline():
            return rebuild_fight(fight.pk)

    def table(self, fight: Fight, *fields: str, **params) -> dict[str, tuple]:
        """Name → the ``fields`` of the pilot table, without the pilots who have none of them."""
        data = self.client.get(reverse("fightlog:api_analysis", args=[fight.pk]), params).json()
        out = {}
        for row in data["pilots"]:
            cells = [sum(row[f].values()) if f.startswith("rep_") else row[f] for f in fields]
            if any(cells):
                self.assertNotIn(row["name"], out, "two rows with one name")
                out[row["name"]] = cells[0] if len(cells) == 1 else tuple(cells)
        return out

    def events(self, fight: Fight, **params) -> list[dict]:
        return self.client.get(reverse("fightlog:api_events", args=[fight.pk]), params).json()["events"]

    def choose(self, fight: Fight, actor: str, pilot: Pilot) -> Fight:
        """What a curator does in the list of unattributed actors."""
        url = reverse("fightlog:edit", args=[fight.pk, "attribute"])
        self.assertEqual(self.client.post(url, {"actor": actor, "pilot": f"p:{pilot.name}"}).status_code, 302)
        fight.refresh_from_db()
        return self.rebuild(fight)


class ShipOnlyLabelTest(MatchingTestCase):
    """ "Boosted by Basilisk" can be several pilots, so each event is named on its own."""

    def setUp(self):
        super().setUp()
        self.cedar.label = SHIP
        self.acts = self.skirmish(self.alpha, self.bravo, self.cedar)
        for k in range(10):
            self.acts.append(Act(3 + k * 9, "rep", self.alpha, self.cedar, 500))
            self.acts.append(Act(6 + k * 9, "rep", self.bravo, self.cedar, 510))

    def test_two_logi_in_one_hull_keep_their_own_reps_in_any_upload_order(self):
        for order in permutations((self.alpha, self.bravo, self.cedar)):
            with self.subTest([p.name for p in order]):
                fight = self.fight(self.acts, *order)
                self.assertEqual(self.table(fight, "rep_out"), {"Alpha": 5000, "Bravo": 5100})
                self.assertEqual(self.table(fight, "rep_in"), {"Cedar": 10100})
                # The label stands for nobody any more, so it is no participant either.
                self.assertFalse(fight.participants.filter(kind=Participant.Kind.SHIP_ONLY).exists())

    def test_reps_of_a_logi_without_a_log_do_not_go_to_the_one_who_uploaded(self):
        self.bravo.character_id = None
        for order in permutations((self.alpha, self.cedar)):
            with self.subTest([p.name for p in order]):
                fight = self.fight(self.acts, *order)
                self.assertEqual(self.table(fight, "rep_out"), {"Alpha": 5000, "Unknown Basilisk": 5100})
                self.assertEqual(self.table(fight, "rep_in"), {"Cedar": 10100})
                unknown = fight.participants.get(kind=Participant.Kind.SHIP_ONLY)
                self.assertEqual((unknown.side.order, unknown.attributed_to), (0, None))

    def test_the_unnamed_rest_still_goes_to_the_only_pilot_left(self):
        self.bravo.character_id = None
        # Alpha's log tells Bravo's hull, and that he is one of ours.
        acts = self.acts + [Act(50 + k, "rep", self.alpha, self.bravo, 1) for k in range(3)]
        fight = self.fight(acts, self.cedar, self.alpha)
        self.assertEqual(self.table(fight, "rep_out"), {"Alpha": 5003, "Bravo": 5100})
        unknown = fight.participants.get(kind=Participant.Kind.SHIP_ONLY)
        self.assertEqual((unknown.attributed_to.name, unknown.attribution_source), ("Bravo", "elimination"))

    def test_the_unnamed_rest_is_nobodys_when_a_log_covers_only_half_of_it(self):
        """Alpha uploaded in the middle of the fight, so the later half can be his or Bravo's."""
        self.bravo.character_id = None
        acts = self.acts + [Act(50 + k, "rep", self.alpha, self.bravo, 1) for k in range(3)]
        fight = self.fight(acts, self.cedar)
        name, text = gamelog(self.alpha, [act for act in acts if act.at < 55])
        with offline():
            log = ingest.accept_upload(self.user, name, text).log
            log.created_at = datetime.fromtimestamp(START + 55, tz=dt_timezone.utc)
            log.save()
            ingest.process_log(log)
        fight = self.rebuild(Fight.objects.get())
        self.assertEqual(self.table(fight, "rep_out"), {"Alpha": 3003, "Unknown Basilisk": 7100})
        # Also when Alpha is the only one whose hull is known.
        acts = [act for act in self.acts if act.src is not self.bravo or act.tgt is not self.alpha]
        acts += self.skirmish(self.eagle) + [Act(4 + k * 9, "rep", self.alpha, self.eagle, 30) for k in range(6)]
        fight = self.fight(acts, self.cedar, self.eagle)
        name, text = gamelog(self.alpha, [act for act in acts if act.at < 55])
        with offline():
            log = ingest.accept_upload(self.user, name, text).log
            log.created_at = datetime.fromtimestamp(START + 55, tz=dt_timezone.utc)
            log.save()
            ingest.process_log(log)
        fight = self.rebuild(Fight.objects.get())
        self.assertEqual(self.table(fight, "rep_out"), {"Alpha": 3180, "Unknown Basilisk": 7100})

    def test_whole_logs_rule_their_pilots_out_after_their_last_line(self):
        """Eagle's hull is named nowhere, and his last shot comes long before the last rep."""
        self.bravo.character_id = None
        acts = self.skirmish(self.cedar, self.delta) + [act for act in self.skirmish(self.eagle) if act.at < 90]
        acts += [Act(3 + k * 9, "rep", self.bravo, to, 500) for k in range(12) for to in (self.cedar, self.delta)]
        fight = self.fight(acts, self.cedar, self.delta, self.eagle)
        self.assertEqual(self.table(fight, "rep_out"), {"Bravo": 12000})

    def test_a_logi_who_came_late_is_still_ruled_out(self):
        """His log starts at login, long before his first line in the fight."""
        self.bravo.character_id = None
        acts = [act for act in self.acts if self.alpha not in (act.src, act.tgt) or act.at > 40]
        acts += [Act(50 + k, "rep", self.alpha, self.bravo, 1) for k in range(3)]
        fight = self.fight(acts, self.cedar, self.alpha)
        self.assertEqual(self.table(fight, "rep_out"), {"Alpha": 2503, "Bravo": 5100})

    def test_a_label_with_a_ticker_is_nobody_from_another_corp(self):
        stranger = Pilot("Secret", "Basilisk", corp="SLUP")
        acts = self.skirmish(self.cedar, self.delta) + [Act(50 + k, "rep", self.bravo, self.delta, 7) for k in range(9)]
        acts += [Act(3 + k * 9, "rep", stranger, self.cedar, 500) for k in range(10)]
        acts += [Act(5 + k * 9, "scram", self.foe, self.cedar) for k in range(10)]
        self.bravo.character_id = None
        real = Act.line

        def with_ticker(act, viewer):
            line = real(act, viewer)
            other = act.tgt if viewer is act.src else act.src
            if line and act.kind != "hit":
                label = "[{corp}] {ship}" if viewer is self.cedar else "{ship} [{corp}]"
                line = line.replace(other.ship, label.format(corp=other.corp, ship=other.ship))
            return line

        with mock.patch.object(Act, "line", with_ticker):
            fight = self.fight(acts, self.cedar, self.delta)
        self.assertEqual(self.table(fight, "rep_out"), {"Bravo": 63, "Unknown Basilisk": 5000})

    def test_one_label_for_three_targets(self):
        self.alpha.label = SHIP
        targets = (self.cedar, self.delta, self.eagle)
        acts = self.skirmish(self.alpha, *targets)
        for i, target in enumerate(targets):
            acts += [Act(3 + i * 2 + k * 9, "rep", self.alpha, target, 500 + i) for k in range(10)]
        for order in ((self.alpha, *targets), (*targets, self.alpha)):
            with self.subTest([p.name for p in order]):
                fight = self.fight(acts, *order)
                self.assertEqual(self.table(fight, "rep_in"), {"Cedar": 5000, "Delta": 5010, "Eagle": 5020})
                self.assertEqual(self.table(fight, "rep_out"), {"Alpha": 15030})

    def test_every_copy_names_the_pilots_when_logs_are_switched_off(self):
        self.alpha.label = SHIP
        fight = self.fight(self.acts, self.cedar, self.alpha, self.bravo)
        for active, given in (
            (("Cedar",), {"Alpha": 5000, "Bravo": 5100}),
            (("Alpha",), {"Alpha": 5000}),
            (("Alpha", "Cedar"), {"Alpha": 5000, "Bravo": 5100}),
            (("Bravo", "Cedar"), {"Alpha": 5000, "Bravo": 5100}),
        ):
            with self.subTest(active):
                logs = ",".join(str(self.logs[name]) for name in active)
                self.assertEqual(self.table(fight, "rep_out", logs=logs), given)
                self.assertEqual(self.table(fight, "rep_in", logs=logs), {"Cedar": sum(given.values())})
        # One log's own view gets the names from the others too.
        view = self.table(fight, "rep_out", perspective=f"log:{self.logs['Cedar']}")
        self.assertEqual(view, {"Alpha": 5000, "Bravo": 5100})

    def test_the_event_list_names_the_pilot_and_keeps_the_label(self):
        fight = self.fight(self.acts, self.alpha, self.bravo, self.cedar)
        rows = self.events(fight, logs=str(self.logs["Cedar"]), kinds="rep_shield")
        self.assertEqual(
            {(r["src"], r["src_raw"], r["amount"]) for r in rows},
            {
                ("Alpha", "Basilisk", 500),
                ("Bravo", "Basilisk", 510),
            },
        )
        bravos = self.events(fight, key="p:Bravo", kinds="rep_shield")
        self.assertEqual(sum(r["amount"] for r in bravos), 5100)

    def test_a_registered_enemy_was_repped_by_his_own_side(self):
        """He is friendly because he is registered here, but his logi is not Bravo, our only pilot in that hull."""
        make_user("spy", [(95000099, "Pyro")])
        self.foe.character_id, self.foe.label, self.bravo.character_id = 95000099, SHIP, None
        logi = Pilot("Hotel", "Basilisk", corp="PSQD")
        acts = self.skirmish(self.bravo, self.cedar, self.delta, foes=(self.foe, logi))
        acts += [Act(3 + k * 9, "rep", logi, self.foe, 500) for k in range(10)]
        acts += [Act(4 + k * 9, "rep", Pilot("India", "Loki", corp="PSQD"), self.foe, 40) for k in range(10)]
        fight = self.fight(acts, self.cedar, self.delta, self.foe)
        self.assertEqual(
            {p.name for p in fight.participants.filter(side__order=1)}, {"Hotel", "Unknown Basilisk", "Unknown Loki"}
        )
        self.assertEqual(self.table(fight, "rep_out"), {"Hotel": 5000, "Unknown Loki": 400})

    def test_named_reps_are_evidence_for_the_sides(self):
        """An ally whom only the reps tie to us: his side does not depend on whose log comes first."""
        ally = Pilot("Hotel", "Basilisk", 95000009, corp="YAGAS")
        acts = self.skirmish(self.cedar) + [Act(3 + k * 6, "rep", ally, self.cedar, 680) for k in range(20)]
        for order in permutations((ally, self.cedar)):
            with self.subTest([p.name for p in order]):
                fight = self.fight(acts, *order)
                self.assertEqual(fight.participants.get(name="Hotel").side.order, 0)
                self.assertEqual(self.table(fight, "rep_out"), {"Hotel": 13600})


class RelogTest(MatchingTestCase):
    """A pilot who logs in again during a fight has a log of each session."""

    FIELDS = ("damage_out", "damage_in", "rep_out", "rep_in", "neut_out", "neut_in", "tackle_out", "tackle_in")

    def orders(self, pilot: Pilot, cut: int, *others: Pilot):
        """Upload orders of a pilot's two sessions among the logs of others."""
        first, second = (pilot, None, cut), (pilot, cut)
        return (first, second, *others), (second, first, *others), (second, *others, first), (*others, first, second)

    def test_a_session_cut_in_two_counts_like_the_whole(self):
        alpha, cedar, delta = self.alpha, self.cedar, self.delta
        acts = self.skirmish(alpha, cedar, delta)
        for k in range(16):
            acts += [Act(3 + k * 7, "rep", alpha, to, 500 + i) for i, to in enumerate((cedar, delta))]
            acts.append(Act(5 + k * 7, "rep", cedar, alpha, 90))
            acts.append(Act(1 + k * 7, "neut", self.foe, alpha, 600))
            acts.append(Act(2 + k * 7, "scram", self.foe, alpha, seen_by=(cedar, delta)))
            acts.append(Act(4 + k * 7, "scram", delta, self.foe, seen_by=(alpha, cedar)))
        for labels in product((NAMED, SHIP), repeat=2):
            alpha.label, cedar.label = labels
            whole = self.table(self.fight(acts, alpha, cedar, delta), *self.FIELDS)
            self.assertEqual(whole["Alpha"], (400, 200, 16016, 1440, 0, 9600, 0, 16))
            for cut in (30, 77):
                for order in self.orders(alpha, cut, cedar, delta):
                    with self.subTest(labels=labels, cut=cut, order=[getattr(o, "name", "Alpha/2") for o in order]):
                        self.assertEqual(self.table(self.fight(acts, *order), *self.FIELDS), whole)

    def test_the_next_rep_cycle_is_no_sign_of_a_clock_that_is_off(self):
        """The sessions are seconds apart, and each cycle is like the one before: same targets, same amounts."""
        targets = (self.cedar, self.delta, self.eagle)
        acts = self.skirmish(self.alpha, *targets)
        acts += [Act(3 + k * 6, "rep", self.alpha, to, 500) for k in range(20) for to in targets for _ in range(4)]
        for order in self.orders(self.alpha, 50, *targets):
            fight = self.fight(acts, *order)
            self.assertEqual(self.table(fight, "rep_out"), {"Alpha": 120000})
            self.assertEqual(set(fight.summary["offsets"].values()), {0})

    def test_a_short_session_runs_on_the_same_clock(self):
        """Four reps are too few to tell that Alpha's PC is ahead, but it is the one he used after the crash too."""
        self.alpha.clock = 5
        acts = self.skirmish(self.alpha, self.cedar)
        acts += [Act(3 + k * 9, "rep", self.alpha, self.cedar, 500 + k) for k in range(12)]
        for order in self.orders(self.alpha, 35, self.cedar):
            fight = self.fight(acts, *order)
            self.assertEqual(fight.summary["logs"], 3)
            self.assertEqual(self.table(fight, "rep_out"), {"Alpha": 6066})

    def test_nobody_gets_the_reps_from_between_two_sessions(self):
        """Alpha crashed twice and uploaded his first and last log, so the reps in between can be his or Bravo's."""
        self.bravo.character_id, self.cedar.label = None, SHIP
        acts = self.skirmish(self.alpha, self.bravo, self.cedar)
        acts += [Act(3 + k * 9, "rep", self.alpha, self.cedar, 500) for k in range(12)]
        acts += [Act(k, "rep", self.alpha, self.bravo, 1) for k in (35, 95)]
        first, last = (self.alpha, None, 40), (self.alpha, 75)
        for order in ((first, last, self.cedar), (last, self.cedar, first)):
            fight = self.fight(acts, *order)
            self.assertEqual(self.table(fight, "rep_out"), {"Alpha": 4502, "Unknown Basilisk": 1500})
        # What came after his last line was not his: that log ran until he uploaded it.
        acts = [act for act in acts if act.kind != "rep" or not 40 <= act.at < 75]
        acts += [Act(200 + k, "rep", self.bravo, self.cedar, 700) for k in range(5)]
        for order in ((first, last, self.cedar), (last, self.cedar, first)):
            self.assertEqual(self.table(self.fight(acts, *order), "rep_out"), {"Alpha": 4502, "Bravo": 3500})


class CuratorChoiceTest(MatchingTestCase):
    """A curator's pilot for a label holds for its events that no other log names."""

    LABEL = "s:{log}:friendly_act:Basilisk"

    def setUp(self):
        super().setUp()
        self.cedar.label = SHIP
        self.acts = self.skirmish(self.alpha, self.bravo, self.cedar)
        for k in range(10):
            self.acts.append(Act(3 + k * 9, "rep", self.alpha, self.cedar, 500))
            self.acts.append(Act(6 + k * 9, "rep", self.bravo, self.cedar, 510))

    def choice(self, fight):
        return fight.attribution_overrides.get()

    def test_a_log_that_is_uploaded_later_corrects_it(self):
        fight = self.fight(self.acts, self.cedar, self.delta_with_shots())
        fight = self.choose(fight, self.LABEL.format(log=self.logs["Cedar"]), self.delta)
        self.assertEqual(self.table(fight, "rep_out"), {"Delta": 10100})
        for pilot, rep_out in (
            (self.alpha, {"Alpha": 5000, "Delta": 5100}),
            (self.bravo, {"Alpha": 5000, "Bravo": 5100}),
        ):
            with offline():
                ingest.process_log(ingest.accept_upload(self.user, *gamelog(pilot, self.acts)).log)
            fight = self.rebuild(Fight.objects.get())
            self.assertEqual(self.table(fight, "rep_out"), rep_out, pilot.name)
            self.assertEqual(self.table(fight, "rep_in"), {"Cedar": 10100}, pilot.name)
            self.assertEqual(self.choice(fight).participant_key, "p:Delta")

    def delta_with_shots(self):
        self.acts += [Act(shot.at, "hit", self.delta, self.foe, 77) for shot in self.skirmish(self.delta)]
        return self.delta

    def test_the_rest_of_a_partly_matched_label_is_offered_and_can_be_corrected(self):
        self.bravo.character_id = None
        hotel = Pilot("Hotel", "Basilisk")
        # Alpha's log tells that Bravo and Hotel were there, so either can have sent the other half.
        acts = self.acts + [Act(50 + k, "rep", self.alpha, to, 1) for to in (self.bravo, hotel) for k in range(3)]
        fight = self.fight(acts, self.alpha, self.cedar)
        self.assertEqual(self.table(fight, "rep_out"), {"Alpha": 5006, "Unknown Basilisk": 5100})
        label = self.LABEL.format(log=self.logs["Cedar"])
        page = self.client.get(reverse("fightlog:fight", args=[fight.pk]))
        self.assertEqual([actor.key for actor in page.context["unknown_actors"]], [label])
        fight = self.choose(fight, label, self.bravo)  # Alpha's own reps stay with Alpha
        self.assertEqual(self.table(fight, "rep_out"), {"Alpha": 5006, "Bravo": 5100})
        fight = self.choose(fight, label, self.alpha)  # a second thought replaces the first
        self.assertEqual(self.table(fight, "rep_out"), {"Alpha": 10106})
        self.assertEqual(self.choice(fight).participant_key, "p:Alpha")

    def test_it_does_no_harm_when_nothing_is_left_of_the_label(self):
        fight = self.fight(self.acts, self.alpha, self.bravo, self.cedar)
        before = self.table(fight, "rep_out", "rep_in", "damage_out", "damage_in")
        fight = self.choose(fight, f"s:{self.logs['Cedar']}:friendly_act:Loki", self.alpha)
        self.assertEqual(self.table(fight, "rep_out", "rep_in", "damage_out", "damage_in"), before)
        self.assertEqual(self.choice(fight).raw_label, "Loki")

    def test_a_pilot_who_is_not_in_the_fight_is_no_choice(self):
        fight = self.fight(self.acts, self.alpha, self.bravo, self.cedar)
        fight = self.choose(fight, self.LABEL.format(log=self.logs["Cedar"]), Pilot("Nobody", "Basilisk"))
        self.assertEqual(self.table(fight, "rep_out"), {"Alpha": 5000, "Bravo": 5100})


class TackleTest(MatchingTestCase):
    """A scram is in the logs of both ends and of everybody who saw it, each with its own labels."""

    def scrams(self, src: Pilot, tgt: Pilot, *seen_by: Pilot, at: int = 4) -> list[Act]:
        return [Act(at + k * 20, "scram", src, tgt, seen_by=seen_by) for k in range(10)]

    def test_ten_scrams_are_ten_whatever_the_labels_and_the_upload_order(self):
        cedar, delta, eagle = self.cedar, self.delta, self.eagle
        for src, tgt in ((self.foe, cedar), (cedar, self.foe)):
            acts = self.skirmish(cedar, delta, eagle) + self.scrams(src, tgt, delta, eagle)
            for labels in product((NAMED, SHIP), repeat=3):
                cedar.label, delta.label, eagle.label = labels
                for order in ((cedar, delta), (delta, cedar), (cedar, eagle, delta), (delta, eagle, cedar)):
                    with self.subTest(src=src.name, labels=labels, order=[p.name for p in order]):
                        fight = self.fight(acts, *order)
                        self.assertEqual(
                            self.table(fight, "tackle_out", "tackle_in"), {src.name: (10, 0), tgt.name: (0, 10)}
                        )

    def test_two_friends_in_the_enemys_hull_do_not_scram_or_neut_each_other(self):
        self.cedar.ship = self.delta.ship = "Muninn"
        self.cedar.label = self.delta.label = SHIP
        acts = self.skirmish(self.cedar, self.delta)
        acts += self.scrams(self.foe, self.cedar) + self.scrams(self.delta, self.foe, at=5)
        for k in range(6):  # Alpha's log tells what our two fly
            acts += [Act(9 + k * 20, "rep", self.alpha, to, 400) for to in (self.cedar, self.delta)]
        fight = self.fight(acts, self.cedar, self.delta, self.alpha)
        self.assertEqual(
            self.table(fight, "tackle_out", "tackle_in"), {"Pyro": (10, 10), "Cedar": (0, 10), "Delta": (10, 0)}
        )
        for act in acts:
            if act.kind == "scram":
                act.kind, act.amount = "neut", 600
        fight = self.fight(acts, self.cedar, self.delta, self.alpha)
        self.assertEqual(
            self.table(fight, "neut_out", "neut_in"), {"Pyro": (6000, 6000), "Cedar": (0, 6000), "Delta": (6000, 0)}
        )

    def test_an_enemy_who_hit_his_own_mate_is_no_friend(self):
        """Cedar and Pyro both uploaded and never shot each other, but both shot Xeno, Pyro only once."""
        self.foe.character_id, self.cedar.label, self.foe.label = 95000099, SHIP, SHIP
        xeno = Pilot("Xeno", "Sabre", corp="PSQD")
        acts = self.skirmish(self.cedar, self.eagle, foes=(xeno,)) + self.skirmish(self.delta, self.eagle)
        acts += [Act(50, "hit", self.foe, xeno, 77), *self.scrams(self.cedar, self.foe)]
        fight = self.fight(acts, self.cedar, self.foe, self.eagle)
        self.assertEqual(self.table(fight, "tackle_out", "tackle_in"), {"Cedar": (10, 0), "Pyro": (0, 10)})

    def test_onlookers_with_different_labels_see_the_same_scrams(self):
        fargo = Pilot("Fargo", "Loki")  # did not upload
        acts = self.skirmish(self.cedar, self.delta) + self.scrams(self.foe, fargo, self.cedar, self.delta)
        for self.cedar.label, self.delta.label in ((NAMED, SHIP), (SHIP, NAMED), (NAMED, NAMED)):
            with self.subTest(cedar=self.cedar.label, delta=self.delta.label):
                fight = self.fight(acts, self.cedar, self.delta)
                self.assertEqual(self.table(fight, "tackle_out", "tackle_in"), {"Pyro": (10, 0), "Fargo": (0, 10)})

    def test_two_tacklers_in_one_hull_on_one_target_stay_apart(self):
        second = Pilot("Pyre", "Muninn", corp="PSQD")
        watchers = (self.delta, self.eagle)
        acts = self.skirmish(self.cedar, *watchers, foes=(self.foe, second))
        acts += self.scrams(self.foe, self.cedar, *watchers) + self.scrams(second, self.cedar, *watchers)
        for labels in ((SHIP, NAMED, SHIP), (NAMED, SHIP, SHIP), (SHIP, SHIP, NAMED), (NAMED, NAMED, NAMED)):
            self.cedar.label, self.delta.label, self.eagle.label = labels
            for order in ((self.cedar, *watchers), (*watchers, self.cedar)):
                with self.subTest(labels=labels, order=[p.name for p in order]):
                    fight = self.fight(acts, *order)
                    self.assertEqual(
                        self.table(fight, "tackle_out", "tackle_in"),
                        {"Pyro": (10, 0), "Pyre": (10, 0), "Cedar": (0, 20)},
                    )

    def test_quick_scrams_find_their_partner_when_one_clock_is_ahead(self):
        """Nothing passes between the two pilots, so nothing tells the rebuild that a clock is off."""
        self.delta.clock = 1
        acts = self.skirmish(self.cedar, self.delta)
        for burst in range(4):
            acts += [Act(5 + burst * 30 + k, "scram", self.foe, self.cedar, seen_by=(self.delta,)) for k in range(3)]
        for order in permutations((self.cedar, self.delta)):
            with self.subTest([p.name for p in order]):
                fight = self.fight(acts, *order)
                self.assertEqual(self.table(fight, "tackle_out", "tackle_in"), {"Pyro": (12, 0), "Cedar": (0, 12)})

    def test_every_copy_names_both_ends_when_logs_are_switched_off(self):
        self.cedar.label = self.eagle.label = SHIP
        acts = self.skirmish(self.cedar, self.delta, self.eagle)
        acts += self.scrams(self.foe, self.cedar, self.delta, self.eagle)
        fight = self.fight(acts, self.eagle, self.cedar, self.delta)
        for name, log in self.logs.items():
            with self.subTest(name):
                table = self.table(fight, "tackle_out", "tackle_in", logs=str(log))
                self.assertEqual(table, {"Pyro": (10, 0), "Cedar": (0, 10)})
        rows = self.events(fight, logs=str(self.logs["Eagle"]), kinds="scram")
        self.assertEqual(
            {(r["src"], r["src_raw"], r["tgt"], r["tgt_raw"]) for r in rows},
            {("Pyro", "Muninn", "Cedar", "Sleipnir")},
        )

    def test_reference_fight(self):
        """Pilot 007 was scrammed twice, Pilot 006 once. The other logs saw both, with ship-only labels."""
        for names in (FIVE_LOGS, FIVE_LOGS[::-1]):
            Fight.objects.all().delete()
            CombatLog.objects.all().delete()
            with offline():
                ingest_fixture(fleet_owner(f"owner of {names[0]}"), names)
            fight = max(Fight.objects.all(), key=lambda f: f.engagements.count())
            named = {k: v for k, v in self.table_of_named(fight).items() if v}
            self.assertEqual(named, {"Pilot 006": 1, "Pilot 007": 2})

    def table_of_named(self, fight: Fight) -> dict[str, int]:
        data = self.client.get(reverse("fightlog:api_analysis", args=[fight.pk])).json()
        return {row["name"]: row["tackle_in"] for row in data["pilots"] if row["kind"] == Participant.Kind.PILOT}


class MissTest(MatchingTestCase):
    """A log with nothing but misses on somebody doesn't tell who that is. The other logs of the fight can."""

    def setUp(self):
        super().setUp()
        self.quick = Pilot("Quick", "Sabre", corp="PSQD")
        # Four hits on Pyro each, and Alpha never lands one on Quick.
        self.acts = self.skirmish(self.alpha, self.bravo)
        self.acts += [Act(5 + k * 9, "miss", self.alpha, self.quick) for k in range(12)]
        self.hits = [Act(20 + k, "hit", self.bravo, self.quick, 70 + k) for k in range(3)]

    def test_another_log_tells_who_it_is(self):
        for order in permutations((self.alpha, self.bravo)):
            with self.subTest([p.name for p in order]):
                fight = self.fight(self.acts + self.hits, *order)
                self.assertEqual(self.table(fight, "hits", "misses", "hit_pct")["Alpha"], (4, 12, 25.0))
                self.assertEqual(fight.participants.get(name="Quick").side.order, 1)
                rows = self.events(fight, kinds="miss", limit=100)
                self.assertEqual({(r["src"], r["tgt"]) for r in rows}, {("Alpha", "Quick")})

    def test_an_overview_label_tells_it_too(self):
        fight = self.fight(self.acts + [Act(30, "scram", self.quick, self.alpha)], self.alpha)
        self.assertEqual(self.table(fight, "hits", "misses")["Alpha"], (4, 12))

    def test_a_miss_in_the_logs_of_both_counts_once(self):
        self.quick.character_id = 96000001
        for acts in (self.acts, self.acts + self.hits):
            for order in permutations((self.alpha, self.quick, self.bravo)):
                with self.subTest([p.name for p in order], hits=len(acts) - len(self.acts)):
                    more = [Act(9 + k * 20, "hit", self.quick, self.bravo, 30) for k in range(5)]
                    fight = self.fight(acts + more, *order)
                    shots = self.table(fight, "hits", "misses")
                    self.assertEqual((shots["Alpha"], shots["Quick"]), ((4, 12), (5, 0)))

    def test_nobody_is_made_up_for_a_name_that_no_log_knows(self):
        asked = []
        real = FakeEsi.universe_ids

        def universe_ids(esi, names):
            asked.extend(names)
            return real(esi, names)

        with mock.patch.object(FakeEsi, "universe_ids", universe_ids):
            fight = self.fight(self.acts, self.alpha, self.bravo)
        self.assertIn("Pyro", asked)
        self.assertNotIn("Quick", asked)
        self.assertEqual(set(fight.participants.values_list("name", flat=True)), {"Alpha", "Bravo", "Pyro"})
        self.assertEqual(self.table(fight, "misses"), {})
        self.assertEqual(self.events(fight, kinds="miss"), [])


class RandomFightsTest(MatchingTestCase):
    """Random reps and scrams, with mixed labels and clocks, against what really happened."""

    FIELDS = ("rep_out", "rep_in", "tackle_out", "tackle_in")

    def world(self, rnd: random.Random) -> tuple[list[Act], list[Pilot]]:
        def pilot(name, hulls, character_id=None, corp="FFEW"):
            return Pilot(name, rnd.choice(hulls), character_id, corp, rnd.choice((NAMED, SHIP)), rnd.choice((0, 1)))

        ours = [pilot(p.name, ("Sleipnir", "Basilisk"), p.character_id) for p in (self.alpha, self.bravo, self.cedar)]
        ours += [pilot(name, ("Sleipnir", "Basilisk")) for name in ("Fargo", "Gamma")]
        foes = [pilot(f"Pyro {i}", ("Muninn", "Sabre"), None if i else 96000000, "PSQD") for i in range(4)]
        uploaders = [p for p in ours + foes if p.character_id]
        acts = self.skirmish(*ours, foes=tuple(foes))
        for _ in range(120):
            team, others = rnd.choice(((ours, foes), (foes, ours)))
            src, at = rnd.choice(team), rnd.randrange(160)
            if rnd.random() < 0.4:
                acts.append(Act(at, "rep", src, rnd.choice([p for p in team if p is not src]), rnd.randrange(100, 104)))
            else:
                acts.append(Act(at, "scram", src, rnd.choice(others), seen_by=tuple(uploaders)))
        return acts, uploaders

    def test_totals_and_names_match_what_happened(self):
        for seed in range(6):
            rnd = random.Random(seed)
            acts, uploaders = self.world(rnd)
            truth: dict[str, Counter] = {}
            for act in acts:
                if act.kind != "hit" and any(act.line(p) for p in uploaders):
                    field, value = ("rep", act.amount) if act.kind == "rep" else ("tackle", 1)
                    truth.setdefault(act.src.name, Counter())[f"{field}_out"] += value
                    truth.setdefault(act.tgt.name, Counter())[f"{field}_in"] += value
            tables = []
            for _ in range(2):
                rnd.shuffle(uploaders)
                fight = self.fight(acts, *uploaders)
                data = self.client.get(reverse("fightlog:api_analysis", args=[fight.pk])).json()
                table: dict[str, Counter] = {}
                for row in data["pilots"]:
                    cells = {f: sum(row[f].values()) if f.startswith("rep_") else row[f] for f in self.FIELDS}
                    table.setdefault(row["name"], Counter()).update(cells)
                tables.append(table)
            with self.subTest(seed=seed):
                self.assertEqual(tables[0], tables[1])  # the upload order changes nothing
                for field in self.FIELDS:
                    self.assertEqual(
                        sum(c[field] for c in table.values()), sum(c[field] for c in truth.values()), field
                    )
                    for pilot in uploaders:
                        self.assertEqual(table[pilot.name][field], truth[pilot.name][field], (pilot.name, field))
                    for name, cells in truth.items():
                        # What nobody could name stays unknown. It never goes to somebody else.
                        self.assertLessEqual(table.get(name, cells)[field], cells[field], (name, field))
