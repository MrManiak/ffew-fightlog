"""Who is on which side: allied corporations, corporation tickers, and pilots or groups moved by hand."""

from collections import Counter, defaultdict
from contextlib import contextmanager
from datetime import datetime, timedelta
from datetime import timezone as dt_timezone
from importlib import import_module
from types import SimpleNamespace
from unittest import mock
from zlib import crc32

from django.apps import apps
from django.contrib.auth.models import User
from django.test import TestCase
from django.urls import reverse

from app_utils.testing import add_character_to_user

from fightlog.analysis import sides
from fightlog.analysis.sides import KillmailEvidence, Party, guess_sides
from fightlog.models import (
    Alliance,
    CombatLog,
    Corporation,
    Fight,
    FightKillmail,
    FriendlyEntity,
    Participant,
    ResolvedName,
    SideOverride,
)
from fightlog.parser import ActorKind
from fightlog.services import curation, ingest, rebuild, resolve, zkb
from fightlog.services.rebuild import rebuild_fight

from .test_deletion import EARLY, LATE, combat_log
from .test_parser import TACKLE
from .test_reference_fight import main_fight
from .utils import (
    ALL_PERMS,
    FFEW_CORP,
    FIGHT_DAY_AFTER,
    FIVE_LOGS,
    SAMPLE_LOG,
    WEFEW_ALLIANCE,
    FakeEsi,
    fleet_owner,
    ingest_fixture,
    make_character,
    make_user,
    offline,
)

LISTENERS = {"Pilot 001": 90000001, "Pilot 006": 90000006, "Pilot 007": 90000007, "Pilot 013": 90000013}
# ticker: (corporation ID, alliance ID, alliance ticker)
CORPS = {
    "FFEW": (FFEW_CORP, WEFEW_ALLIANCE, "WEFEW"),
    "SIS": (98000005, WEFEW_ALLIANCE, "WEFEW"),
    "OLDC": (98000001, 99000001, "OLDA"),
    "NEWC": (98000002, 99000002, "NEWA"),
    "MATE": (98000003, 99000002, "NEWA"),
    "THRD": (98000004, None, None),
}


def esi(**pilots: str) -> FakeEsi:
    """An ESI that knows CORPS, our listeners, and these pilots ("Enemy_X" is Enemy X) with their corporation's ticker."""
    names = {**dict.fromkeys(LISTENERS, "FFEW"), **{name.replace("_", " "): t for name, t in pilots.items()}}
    data = {"characters": {}, "corporations": {}, "alliances": {}}
    for ticker, (corp_id, alliance_id, alliance_ticker) in CORPS.items():
        data["corporations"][str(corp_id)] = {"name": f"{ticker} Inc", "ticker": ticker, "alliance_id": alliance_id}
        if alliance_id:
            data["alliances"][str(alliance_id)] = {"name": f"{alliance_ticker} Alliance", "ticker": alliance_ticker}
    for name, ticker in names.items():
        character_id = LISTENERS.get(name) or 95000000 + crc32(name.encode()) % 1000000
        corp_id, alliance_id, _ = CORPS[ticker]
        data["characters"][name] = {"id": character_id, "corporation_id": corp_id, "alliance_id": alliance_id}
    return FakeEsi(data)


@contextmanager
def esi_down(*calls: str):
    """These ESI calls fail; all of them by default."""
    calls = calls or ("universe_ids", "universe_names", "affiliations", "corporation", "alliance", "system")
    fail = mock.Mock(side_effect=RuntimeError("ESI is down"))
    with mock.patch.multiple("fightlog.services.resolve", **{f"esi_{call}": fail for call in calls}):
        yield


@contextmanager
def days_later(days: int, corps: dict | None = None, **names: str):
    """The clock and ESI so long after the fight. ``corps``: entries of CORPS that have changed by then."""
    now = datetime(2026, 10, 25, 22, tzinfo=dt_timezone.utc) + timedelta(days=days)
    with mock.patch.dict(CORPS, corps or {}):
        fake = esi(**names)
    with mock.patch("django.utils.timezone.now", return_value=now), offline(), fake.patched():
        yield fake


def pilots(fight: Fight, **filters):
    return fight.participants.filter(kind=Participant.Kind.PILOT, **filters).select_related("side").order_by("name")


def where(fight: Fight, **filters) -> dict[str, int | None]:
    """Pilot → order of their side (None = Unknown)."""
    return {p.name: p.side.order if p.side else None for p in pilots(fight, **filters)}


def orders(fight: Fight, **filters) -> set[int | None]:
    return set(where(fight, **filters).values())


class SidesTestCase(TestCase):
    def setUp(self):
        self.user = fleet_owner(permissions=ALL_PERMS)
        self.client.force_login(self.user)

    def upload(self, listener: str, *labels: str, minute: str = EARLY, more: str = "") -> Fight:
        """A log of ``listener`` shooting everyone in ``labels``, with ``more`` lines after that. Returns the rebuilt
        fight it is in."""
        minutes = [f"20:{19 + i}:" if minute == EARLY else f"22:{40 + i}:" for i in range(len(labels))]
        data = combat_log(listener, *zip(minutes, labels)) + more.encode()
        name = f"20261025_{'195145' if minute == EARLY else '195146'}_{LISTENERS.get(listener, 95999999)}.txt"
        if minute != EARLY:
            data = data.replace(b"19:51:45", b"19:51:46")
        result = ingest.accept_upload(self.user, name, data)
        self.assertTrue(result.ok, result.message)
        (fight_id,) = ingest.process_log(result.log)
        rebuild_fight(fight_id)
        return Fight.objects.get(pk=fight_id)

    def register(self, fake: FakeEsi, name: str):
        """Make a pilot of ``fake`` a character of another user, as a member's alt with the enemy would be."""
        pilot = fake.data["characters"][name]
        corp = fake.data["corporations"][str(pilot["corporation_id"])]
        alliance_id = pilot.get("alliance_id")
        alliance = fake.data["alliances"][str(alliance_id)]["ticker"] if alliance_id else ""
        character = make_character(pilot["id"], name, pilot["corporation_id"], corp["ticker"], alliance_id, alliance)
        add_character_to_user(User.objects.filter(username="spy").first() or make_user("spy"), character)

    def edit(self, fight: Fight, action: str, **data):
        with self.captureOnCommitCallbacks(execute=False):
            return self.client.post(reverse("fightlog:edit", args=[fight.pk, action]), data, follow=True)

    def move(self, fight: Fight, keys: list[str], side) -> Fight:
        """Post the "Move pilots to a side" form, then rebuild."""
        self.edit(fight, "side", keys=keys, side=getattr(side, "pk", side))
        return self.rebuild(fight)

    def rebuild(self, fight: Fight) -> Fight:
        rebuild_fight(fight.pk)
        return Fight.objects.get(pk=fight.pk)


class TickerTest(SidesTestCase):
    """What a corporation ticker in a log means, whatever we have on file for the pilots carrying it."""

    def who(self, fight: Fight) -> dict[str, tuple]:
        return {
            p.name: (p.corporation_ticker, p.corporation_id, p.alliance_ticker, p.alliance_id) for p in pilots(fight)
        }

    def test_an_enemy_who_changed_corporation_does_not_rename_his_new_mates(self):
        with offline(), esi(Enemy_X="OLDC").patched():
            first = self.upload("Pilot 001", "Enemy X[OLDC](Rifter)")
        self.assertEqual(self.who(first)["Enemy X"], ("OLDC", 98000001, "OLDA", 99000001))
        with offline(), esi(Enemy_X="NEWC", Enemy_Y="NEWC", Enemy_Z="NEWC").patched():
            labels = [f"Enemy {x}[NEWC](Rifter)" for x in "XYZ"]
            fight = self.upload("Pilot 006", *labels, minute=LATE)
        self.assertNotEqual(fight.pk, first.pk)
        who = self.who(fight)
        for name in ("Enemy X", "Enemy Y", "Enemy Z"):
            self.assertEqual(who[name], ("NEWC", 98000002, "NEWA", 99000002), name)
        self.assertEqual(where(fight), {"Pilot 006": 0, "Enemy X": 1, "Enemy Y": 1, "Enemy Z": 1})
        self.assertIn("WEFEW vs NEWA", fight.title)

    def test_an_enemy_first_seen_on_a_killmail_has_his_alliance_in_later_fights(self):
        with days_later(0, Enemy_X="NEWC") as fake:
            resolve.resolve_character_ids([fake.data["characters"]["Enemy X"]["id"]])
        with days_later(5, Enemy_X="NEWC"):
            fight = self.upload("Pilot 001", "Enemy X[NEWC](Rifter)")
        self.assertEqual(self.who(fight)["Enemy X"], ("NEWC", 98000002, "NEWA", 99000002))
        self.assertIn("WEFEW vs NEWA", fight.title)

    def test_a_recruit_does_not_bring_his_old_alliance_to_our_side(self):
        with offline(), esi(Recruit="OLDC", Enemy_Y="OLDC").patched():
            self.upload("Pilot 001", "Recruit[OLDC](Rifter)", "Enemy Y[OLDC](Rifter)")
        now = esi(Recruit="FFEW", Enemy_Y="OLDC", Enemy_Z="OLDC")
        add_character_to_user(self.user, make_character(now.data["characters"]["Recruit"]["id"], "Recruit"))
        with offline(), now.patched():
            labels = ("Recruit[FFEW](Rifter)", "Enemy Y[OLDC](Rifter)", "Enemy Z[OLDC](Rifter)")
            fight = self.upload("Pilot 006", *labels, minute=LATE)
        self.assertEqual(where(fight), {"Pilot 006": 0, "Recruit": 0, "Enemy Y": 1, "Enemy Z": 1})
        self.assertEqual(self.who(fight)["Recruit"], ("FFEW", FFEW_CORP, "WEFEW", WEFEW_ALLIANCE))
        self.assertEqual(self.who(fight)["Enemy Z"], ("OLDC", 98000001, "OLDA", 99000001))

    def test_nor_does_a_recruit_whose_own_log_is_the_only_one(self):
        """No label shows his corporation, and what we have on file is from before he joined."""
        with days_later(-10, Recruit="OLDC", Enemy_Y="OLDC"):
            resolve.corporations(row.corporation_id for row in resolve.resolve_names({"Recruit", "Enemy Y"}).values())
        now = {"Recruit": "FFEW", "Enemy_Y": "OLDC", "Enemy_Z": "OLDC"}
        for days in (0, 12):
            with days_later(days, **now) as fake:
                if not days:
                    character_id = fake.data["characters"]["Recruit"]["id"]
                    add_character_to_user(self.user, make_character(character_id, "Recruit"))
                    fight = self.upload("Recruit", "Enemy Y[OLDC](Rifter)", "Enemy Z[OLDC](Rifter)")
                rebuild.mark_stale([fight.pk])
                fight = self.rebuild(fight)
            self.assertEqual(where(fight), {"Recruit": 0, "Enemy Y": 1, "Enemy Z": 1}, days)
            self.assertEqual(self.who(fight)["Recruit"], ("FFEW", FFEW_CORP, "WEFEW", WEFEW_ALLIANCE))

    def test_a_failed_lookup_leaves_what_we_know_as_old_as_it_was(self):
        """ESI finds the recruit but doesn't say where he is. The next rebuild asks again."""
        with days_later(-10, Recruit="OLDC"):
            resolve.resolve_names({"Recruit"})
        now = {"Recruit": "FFEW", "Enemy_Y": "OLDC"}
        with days_later(0, **now) as fake:
            add_character_to_user(self.user, make_character(fake.data["characters"]["Recruit"]["id"], "Recruit"))
            with esi_down("affiliations"):
                fight = self.upload("Recruit", "Enemy Y[OLDC](Rifter)")
        self.assertFalse(ResolvedName.objects.filter(name="Enemy Y").exists())
        with days_later(1, **now):
            rebuild.mark_stale([fight.pk])
            fight = self.rebuild(fight)
        self.assertEqual(where(fight), {"Recruit": 0, "Enemy Y": 1})

    def test_a_member_who_left_for_the_enemy_later_was_still_ours(self):
        with days_later(0, Enemy_Y="OLDC"):
            fight = self.upload("Pilot 001", "Enemy Y[OLDC](Rifter)")
        with days_later(9, Enemy_Y="OLDC", **{"Pilot 001": "OLDC"}):
            rebuild.mark_stale([fight.pk])
            fight = self.rebuild(fight)
        self.assertEqual(where(fight), {"Pilot 001": 0, "Enemy Y": 1})

    def test_a_corporation_nobody_is_known_to_be_in_keeps_just_its_ticker(self):
        with offline(), esi(Enemy_X="OLDC").patched():
            self.upload("Pilot 001", "Enemy X[OLDC](Rifter)")
            fight = self.upload("Pilot 006", "Enemy X[NEWC](Rifter)", "Stranger[NEWC](Rifter)", minute=LATE)
        self.assertEqual(self.who(fight)["Enemy X"], ("NEWC", None, "", None))
        self.assertEqual(self.who(fight)["Stranger"], ("NEWC", None, "", None))
        self.assertEqual(orders(fight, corporation_ticker="NEWC"), {1})
        self.assertEqual(set(curation.side_groups(fight)), {f"g:a:{WEFEW_ALLIANCE}", "g:ct:NEWC"})

    def test_a_pilot_esi_does_not_know_joins_the_others_with_his_ticker(self):
        with offline(), esi(Enemy_Y="NEWC").patched():
            fight = self.upload("Pilot 001", "Stranger[NEWC](Rifter)", "Enemy Y[NEWC](Rifter)")
        self.assertEqual(self.who(fight)["Stranger"], self.who(fight)["Enemy Y"])
        self.assertEqual(self.who(fight)["Stranger"], ("NEWC", 98000002, "NEWA", 99000002))

    def test_a_corporation_that_cannot_be_checked_stays_with_its_own_pilot(self):
        """The name cache has a corporation whose ticker we never got, and ESI is down."""
        ResolvedName.objects.create(
            name="Enemy X",
            character_id=95000001,
            corporation_id=98000001,
            alliance_id=99000001,
            resolved_at=datetime.now(dt_timezone.utc),
        )
        with offline(), esi_down():
            fight = self.upload("Pilot 001", *[f"Enemy {x}[NEWC](Rifter)" for x in "XYZ"])
        self.assertEqual(self.who(fight)["Enemy X"], ("NEWC", 98000001, "", 99000001))
        self.assertEqual(self.who(fight)["Enemy Y"], ("NEWC", None, "", None))
        self.assertEqual(self.who(fight)["Enemy Z"], ("NEWC", None, "", None))
        self.assertEqual(where(fight)["Enemy Y"], 1)

    def test_the_cached_ticker_is_still_checked_while_esi_is_down(self):
        with offline(), esi(Enemy_X="OLDC").patched():
            self.upload("Pilot 001", "Enemy X[OLDC](Rifter)")
        with offline(), esi_down():
            fight = self.upload("Pilot 006", "Enemy X[NEWC](Rifter)", "Enemy Y[NEWC](Rifter)", minute=LATE)
        self.assertEqual(self.who(fight)["Enemy X"], ("NEWC", None, "", None))
        self.assertEqual(self.who(fight)["Enemy Y"], ("NEWC", None, "", None))


class IdentifyTest(TestCase):
    """Labels, killmails and ESI put together, without a fight around them."""

    NOW = datetime(2026, 10, 26, tzinfo=dt_timezone.utc)

    def identify(self, labels: dict, resolved: dict | None = None, killmails: dict | None = None, corps=None):
        """``labels``: pilot → (corp ticker, alliance ticker). ``resolved``: pilot → (corp ID, alliance ID, days ago)."""
        actors = {
            f"p:{name}": {"key": f"p:{name}", "kind": ActorKind.PILOT, "name": name, "corp": corp, "alliance": alliance}
            for name, (corp, alliance) in labels.items()
        }
        names = {
            name: SimpleNamespace(
                character_id=i + 1,
                corporation_id=corp_id,
                alliance_id=alliance_id,
                resolved_at=self.NOW - timedelta(days=days),
            )
            for i, (name, (corp_id, alliance_id, days)) in enumerate((resolved or {}).items())
        }
        corps = corps if corps is not None else {1: ("ONE", 10), 2: ("TWO", 20), 3: ("TRE", 10)}
        found = rebuild.identify(
            actors,
            names,
            {f"p:{name}": who for name, who in (killmails or {}).items()},
            {
                i: Corporation(id=i, ticker=t, alliance_id=a, fetched_at=self.NOW - timedelta(days=5))
                for i, (t, a) in corps.items()
            },
            {i: Alliance(id=i, ticker=t) for i, t in ((10, "TEN"), (20, "TWNTY"))},
            self.NOW,
        )
        return {
            key[2:]: (i["corp_id"], i["corp_ticker"], i["alliance_id"], i["alliance_ticker"])
            for key, i in found.items()
        }

    def test_killmails_win_and_their_alliance_holds_for_the_whole_corporation(self):
        who = self.identify(
            {"Victim": ("ONE", None), "Mate": ("ONE", None), "Listener": (None, None)},
            {"Victim": (2, 20, 1), "Listener": (1, 10, 1)},
            {"Victim": (1, 1, 20)},
        )
        self.assertEqual(set(who.values()), {(1, "ONE", 20, "TWNTY")})

    def test_the_answer_closest_to_the_fight_decides_which_alliance_a_corporation_is_in(self):
        labels = {"Early": ("ONE", None), "Late": ("ONE", None), "Unknown": ("ONE", None)}
        who = self.identify(labels, {"Early": (1, 20, 20), "Late": (1, None, 1)})
        self.assertEqual(set(who.values()), {(1, "ONE", None, "")})
        who = self.identify(labels, {"Early": (1, 20, 20), "Late": (1, 20, 10)})
        self.assertEqual(set(who.values()), {(1, "ONE", 10, "TEN")})
        # Asked again after the fight.
        who = self.identify(labels, {"Early": (1, 20, 1), "Late": (1, None, -8)})
        self.assertEqual(set(who.values()), {(1, "ONE", 20, "TWNTY")})

    def test_an_alliance_ticker_from_one_label_holds_for_the_whole_corporation(self):
        who = self.identify({"Seen by logi": ("NEW", "TEN"), "Shot": ("NEW", None)}, {"Shot": (2, 20, 9)})
        self.assertEqual(set(who.values()), {(None, "NEW", 10, "TEN")})

    def test_an_alliance_ticker_alone_is_not_a_corporation(self):
        """Overview labels with one ticker are read as the corporation's until a log shows otherwise."""
        who = self.identify(
            {"A": ("TEN", None), "B": ("TEN", None), "C": ("TEN", None)}, {"A": (1, 10, 1), "B": (3, 10, 1)}
        )
        self.assertEqual(who["A"], (1, "ONE", 10, "TEN"))
        self.assertEqual(who["B"], (3, "TRE", 10, "TEN"))
        self.assertEqual(who["C"], (None, "", 10, "TEN"))

    def test_nothing_known(self):
        who = self.identify({"A": (None, None), "B": ("NEW", None)}, {"A": (None, None, 1)}, corps={})
        self.assertEqual(who, {"A": (None, "", None, ""), "B": (None, "NEW", None, "")})


class AlliedCorporationTest(SidesTestCase):
    def ally(self, kind: str, name: str):
        self.client.post(reverse("fightlog:friendlies"), {"entity_type": kind, "identifier": name})
        self.assertTrue(FriendlyEntity.objects.exists())

    def bumped(self, fight: Fight) -> Fight:
        rebuild.mark_stale([fight.pk])
        return self.rebuild(fight)

    def test_listing_a_corporation_makes_it_friendly_and_leaves_its_alliance_alone(self):
        with offline(), esi(Ally="NEWC", Ally_Two="NEWC", Other="MATE").patched():
            fight = self.upload("Pilot 001", "Ally[NEWC](Rifter)", "Ally Two[NEWC](Rifter)", "Other[MATE](Rifter)")
            self.assertEqual(where(fight), {"Pilot 001": 0, "Ally": 1, "Ally Two": 1, "Other": 1})
            self.ally("corporation", "NEWC Inc")
            fight = self.bumped(fight)
            self.assertEqual(where(fight), {"Pilot 001": 0, "Ally": 0, "Ally Two": 0, "Other": 1})
            ally = fight.participants.get(name="Ally")
            self.assertEqual((ally.alliance_id, ally.alliance_ticker), (99000002, "NEWA"))
            FriendlyEntity.objects.all().delete()
            self.assertEqual(where(self.bumped(fight)), {"Pilot 001": 0, "Ally": 1, "Ally Two": 1, "Other": 1})

    def test_listing_our_own_corporation_takes_nobody_from_our_side(self):
        """Mate, of another corporation in our alliance, is only seen being tackled."""
        line = TACKLE.format(src="Rifter [OLDC] [Foe]", tgt="<u><b>Rifter [SIS] [Mate]</b></u>")
        more = "".join(f"[ 2026.10.25 20:20:{i:02d} ] (combat) {line}\n" for i in range(5))
        with offline(), esi(Foe="OLDC", Mate="SIS").patched():
            fight = self.upload("Pilot 001", "Foe[OLDC](Rifter)", more=more)
            before = {"Pilot 001": 0, "Mate": 0, "Foe": 1}
            self.assertEqual(where(fight), before)
            self.ally("corporation", "FFEW Inc")
            self.assertEqual(where(self.bumped(fight)), before)

    def test_listing_our_own_corporation_lets_no_enemy_in(self):
        """Foe is registered here. The corporation we listed is still the one he fought."""
        with offline(), esi(Foe="OLDC", Foe_Two="OLDC").patched() as fake:
            self.register(fake, "Foe")
            self.ally("corporation", "FFEW Inc")
            fight = self.upload("Pilot 001", "Foe[OLDC](Rifter)", "Foe Two[OLDC](Rifter)")
        self.assertEqual(where(fight), {"Pilot 001": 0, "Foe": 0, "Foe Two": 1})

    def test_a_registered_pilot_of_a_listed_corporation_brings_no_enemy_along(self):
        """We listed the corporation, not the alliance it is in, and that one shot at us."""
        with offline(), esi(Ally="NEWC", Ally_Two="NEWC", Other="MATE").patched() as fake:
            self.register(fake, "Ally")
            self.ally("corporation", "NEWC Inc")
            fight = self.upload("Pilot 001", "Ally[NEWC](Rifter)", "Ally Two[NEWC](Rifter)", "Other[MATE](Rifter)")
        self.assertEqual(where(fight), {"Pilot 001": 0, "Ally": 0, "Ally Two": 0, "Other": 1})

    def test_listing_a_corporation_on_the_reference_fight(self):
        with offline():
            ingest_fixture(self.user, [SAMPLE_LOG])
            fight = Fight.objects.get()
            before = where(fight)
            self.ally("corporation", "Baba Yagas")
            fight = self.bumped(fight)
        yagas = where(fight, corporation_ticker="YAGAS")
        self.assertEqual((len(yagas), set(yagas.values())), (10, {0}))
        self.assertEqual(where(fight), {**before, **yagas})


class MoveTest(SidesTestCase):
    """The reference fight, with moves made through the fight page's form."""

    @classmethod
    def setUpTestData(cls):
        cls.owner = fleet_owner(permissions=ALL_PERMS)
        with offline(zkb=True):
            ingest_fixture(cls.owner, FIVE_LOGS)
            fight = main_fight()
            zkb.link_fight(fight, now=FIGHT_DAY_AFTER)
            rebuild.mark_stale([fight.pk])
            rebuild_fight(fight.pk)
        cls.pk = fight.pk

    def setUp(self):
        self.user = self.owner
        self.client.force_login(self.user)
        self.fight = Fight.objects.get(pk=self.pk)
        self.friendly, self.hostile = self.fight.sides.get(order=0), self.fight.sides.get(order=1)
        self.ours = f"g:a:{WEFEW_ALLIANCE}"
        self.enemies = "g:a:99015161"
        self.before = where(self.fight)

    def rebuild(self, fight: Fight) -> Fight:
        with offline():
            return super().rebuild(fight)

    def test_one_pilot_moves_alone(self):
        for ticker, side in (("WEFEW", self.hostile), ("-PS-", self.friendly)):
            pilot = pilots(self.fight, alliance_ticker=ticker, has_log=False).first()
            fight = self.move(self.fight, [pilot.key], side)
            self.assertEqual(where(fight), {**self.before, pilot.name: side.order}, ticker)
            self.assertEqual(fight.title, self.fight.title)
            self.assertEqual(list(where(fight, side_source="manual")), [pilot.name])
            SideOverride.objects.all().delete()

    def test_every_pilot_of_a_group_moved_moves_the_group(self):
        yagas = pilots(self.fight, corporation_ticker="YAGAS")
        self.move(self.fight, [p.key for p in yagas], self.hostile)
        with mock.patch("fightlog.services.rebuild.guess_sides", wraps=guess_sides) as guess:
            rebuild.mark_stale([self.pk])
            self.rebuild(self.fight)
        result = guess_sides(*guess.call_args.args, **guess.call_args.kwargs)
        self.assertEqual(result.side_of_group["a:1900696668"], 1)

    def test_a_whole_group_moves(self):
        moved = where(self.fight, alliance_ticker="-PS-")
        self.assertGreater(len(moved), 20)
        fight = self.move(self.fight, [self.enemies], self.friendly)
        self.assertEqual(orders(fight, alliance_ticker="-PS-"), {0})
        self.assertEqual(set(where(fight, side_source="manual")), set(moved))
        moves = SideOverride.objects.all()
        self.assertIn(self.enemies, {move.participant_key for move in moves})
        self.assertEqual({(move.participant_key[:2], move.side) for move in moves}, {("g:", self.friendly)})
        change = fight.changes.first()
        self.assertEqual(change.details, {"moved": [f"-PS- ({len(moved)} pilots)"], "side": self.friendly.name})

    def test_a_group_moved_to_unknown_stays_unknown_and_changes_nobody_else(self):
        moved = where(self.fight, alliance_ticker="-PS-")
        fight = self.move(self.fight, [self.enemies], 0)
        self.assertEqual(where(fight), {**self.before, **dict.fromkeys(moved)})
        rebuild.mark_stale([self.pk])
        self.assertEqual(where(self.rebuild(fight)), {**self.before, **dict.fromkeys(moved)})

    def test_the_latest_choice_counts(self):
        one, two = pilots(self.fight, alliance_ticker="-PS-")[:2]
        self.move(self.fight, [one.key], self.friendly)
        # The whole group, later: his own move is history.
        fight = self.move(self.fight, [self.enemies], 0)
        self.assertEqual(orders(fight, alliance_ticker="-PS-"), {None})
        # One pilot of it, later still: he leaves the others.
        fight = self.move(self.fight, [two.key], self.friendly)
        sides = where(fight, alliance_ticker="-PS-")
        self.assertEqual(sides.pop(two.name), 0)
        self.assertEqual(set(sides.values()), {None})
        # Chosen together with his group, he goes where it goes.
        fight = self.move(self.fight, [two.key, self.enemies], self.hostile)
        self.assertEqual(orders(fight, alliance_ticker="-PS-"), {1})
        self.assertEqual(set(SideOverride.objects.values_list("side__order", flat=True)), {1})

    def test_undoing_a_move(self):
        pilot = pilots(self.fight, alliance_ticker="-PS-").first()
        self.move(self.fight, [self.enemies], self.friendly)
        self.move(self.fight, [pilot.key], 0)
        fight = self.move(self.fight, [pilot.key], "auto")
        self.assertEqual(where(fight)[pilot.name], 0)  # back with his group
        # He is only moved with his group now, which one pilot can't undo.
        self.assertContains(self.edit(fight, "side", keys=[pilot.key], side="auto"), "goes back with that group")
        fight = self.move(self.fight, [self.enemies], "auto")
        self.assertEqual(where(fight), self.before)
        self.assertEqual(where(fight, side_source="manual"), {})
        self.assertEqual(fight.changes.first().details["side"], "guessed again")
        changes, version = fight.changes.count(), fight.data_version
        response = self.edit(fight, "side", keys=[self.enemies], side="auto")
        self.assertContains(response, "Nothing to undo")
        fight.refresh_from_db()
        self.assertEqual((fight.changes.count(), fight.data_version), (changes, version))

    def test_only_pilots_and_groups_of_this_fight_can_be_moved(self):
        key = pilots(self.fight, alliance_ticker="-PS-").first().key
        stale = ["p:Nobody", "g:a:1", "g:i:" + key, "g:", ""]
        response = self.edit(self.fight, "side", keys=[key, key, *stale], side=self.friendly.pk)
        self.assertContains(response, "no longer in this fight")
        self.assertEqual(list(SideOverride.objects.values_list("participant_key", flat=True)), [key])
        self.edit(self.fight, "side", keys=stale, side=self.friendly.pk)
        self.assertEqual(SideOverride.objects.count(), 1)

    def test_the_form_offers_groups_under_the_key_the_next_rebuild_uses(self):
        def offered():
            page = self.client.get(reverse("fightlog:fight", args=[self.pk]))
            return page, {g.key: {p.key for p in g.pilots} for g in page.context["side_groups"]}

        page, groups = offered()
        self.assertContains(page, "Whole alliance or corporation")
        self.assertContains(page, f'<option value="{self.ours}">WEFEW (27 pilots) — Friendly')
        self.assertNotIn("g:c:98754582", groups)
        # An ally listed since the last rebuild already counts.
        FriendlyEntity.objects.create(entity_type="corporation", entity_id=98754582, ticker="YAGAS")
        page, groups = offered()
        self.assertContains(page, '<option value="g:c:98754582">YAGAS (10 pilots) — ')
        with mock.patch("fightlog.services.rebuild.guess_sides", wraps=guess_sides) as guess:
            rebuild.mark_stale([self.pk])
            self.rebuild(self.fight)
        rebuilt = defaultdict(set)
        for key, party in guess.call_args.args[0].items():
            if key.startswith("p:") and party.group != f"i:{key}":
                rebuilt["g:" + party.group].add(key)
        self.assertEqual(groups, rebuilt)

    def test_moves_from_before_groups_could_be_moved(self):
        """One pilot took his whole group along. The migration keeps what the page showed since."""
        keep_moved_groups = import_module("fightlog.migrations.0004_group_moves").keep_moved_groups
        yagas = self.fight.participants.filter(corporation_ticker="YAGAS")
        side = self.hostile if orders(self.fight, corporation_ticker="YAGAS") == {0} else self.friendly
        SideOverride.objects.create(fight=self.fight, participant_key=yagas.first().key, side=side, user=self.user)
        keep_moved_groups(apps, None)
        self.assertEqual(SideOverride.objects.count(), 1)  # the others are elsewhere: he was moved alone
        yagas.update(side=side)
        keep_moved_groups(apps, None)
        moves = list(SideOverride.objects.all())
        self.assertEqual({(m.side, m.user) for m in moves}, {(side, self.user)})
        self.assertIn("g:c:98754582", {m.participant_key for m in moves})
        rebuild.mark_stale([self.pk])
        fight = self.rebuild(self.fight)
        self.assertEqual(orders(fight, corporation_ticker="YAGAS"), {side.order})
        group = next(
            key for key, g in curation.side_groups(fight).items() if "YAGAS" in {p.corporation_ticker for p in g.pilots}
        )
        self.assertEqual(where(self.move(fight, [group], "auto")), self.before)
        self.assertFalse(SideOverride.objects.exists())
        # A move to Unknown never took anybody along.
        SideOverride.objects.create(fight=self.fight, participant_key=yagas.first().key, side=None)
        yagas.update(side=None)
        keep_moved_groups(apps, None)
        self.assertEqual(SideOverride.objects.count(), 1)

    def test_a_pilot_taken_out_of_such_a_group_stays_out(self):
        """He was moved to Unknown, the only side a pilot could be moved to alone. The others stay moved."""
        first, second = self.fight.participants.filter(corporation_ticker="YAGAS")[:2]
        side = self.hostile if orders(self.fight, corporation_ticker="YAGAS") == {0} else self.friendly
        for pilot, to in ((first, side), (second, None)):
            SideOverride.objects.create(fight=self.fight, participant_key=pilot.key, side=to)
        self.fight.participants.filter(corporation_ticker="YAGAS").update(side=side)
        self.fight.participants.filter(pk=second.pk).update(side=None)
        import_module("fightlog.migrations.0004_group_moves").keep_moved_groups(apps, None)
        rebuild.mark_stale([self.pk])
        sides = where(self.rebuild(self.fight), corporation_ticker="YAGAS")
        self.assertIsNone(sides.pop(second.name))
        self.assertEqual(set(sides.values()), {side.order})
        # The first keeps his own move too: a re-parse may find him in another corporation. But he was moved with the
        # group, so he alone can't be sent back.
        self.assertIn(first.key, SideOverride.objects.values_list("participant_key", flat=True))
        self.assertContains(self.edit(self.fight, "side", keys=[first.key], side="auto"), "goes back with that group")

    def test_such_a_group_takes_nobody_along_who_shares_a_corporation_with_it(self):
        """One pilot of a corporation was still on file with its former alliance."""
        ps = list(self.fight.participants.filter(alliance_ticker="-PS-").order_by("pk"))
        moved, other = ps[0], ps[1]
        stays = Participant.objects.filter(pk__in=[p.pk for p in ps[1:]])
        Participant.objects.filter(pk=moved.pk).update(alliance_id=99000001, alliance_ticker="OLDA", side=self.friendly)
        stays.update(corporation_id=moved.corporation_id, corporation_ticker=moved.corporation_ticker)
        SideOverride.objects.create(fight=self.fight, participant_key=moved.key, side=self.friendly)
        import_module("fightlog.migrations.0004_group_moves").keep_moved_groups(apps, None)
        moves = set(SideOverride.objects.values_list("participant_key", flat=True))
        self.assertEqual(moves, {moved.key, "g:a:99000001", "g:at:OLDA"})
        self.assertEqual(other.alliance_ticker, "-PS-")

    def test_a_merge_keeps_group_moves(self):
        self.move(self.fight, [self.enemies], self.friendly)
        survivor = Fight.objects.create(
            title="Curated", start_at=self.fight.start_at, end_at=self.fight.end_at, is_curated=True
        )
        Fight.objects.filter(pk=self.pk).update(is_curated=False)
        with self.captureOnCommitCallbacks(execute=False):
            merged = curation.merge_fights([Fight.objects.get(pk=self.pk), survivor], self.user)
        self.assertEqual(merged.pk, survivor.pk)
        self.assertEqual(orders(self.rebuild(merged), alliance_ticker="-PS-"), {0})

    def shown(self) -> dict[str, tuple]:
        """Everything the page shows about who is who."""
        rows = Participant.objects.filter(fight=self.pk).select_related("side", "attributed_to")
        fields = ("side", "side_source", "side_confidence", "hint", "ships", "attributed_to", "attribution_source")
        return {p.key: tuple(str(getattr(p, field)) for field in fields) for p in rows}

    def test_a_registered_enemy_changes_only_his_own_side(self):
        rebuild.mark_stale([self.pk])
        self.rebuild(self.fight)
        before = self.shown()
        enemies = pilots(self.fight, side=self.hostile)
        # One whose neuts only elimination can name, and one of two who can have sent some others.
        chosen = [enemies.get(ships="Bhaalgorn"), enemies.filter(ships="Cenotaph").first()]
        self.assertIn(chosen[0].name, {row[5] for row in before.values()})
        for enemy in chosen:
            self.register(FakeEsi(), enemy.name)
            rebuild.mark_stale([self.pk])
            fight = self.rebuild(self.fight)
            row = fight.participants.get(key=enemy.key)
            self.assertEqual((row.side.order, row.side_confidence, row.hint, row.is_aa_member), (0, 1.0, "", True))
            before[enemy.key] = (self.friendly.name, "auto", "1.0", *before[enemy.key][3:])
            # What only its ship tells to be his goes with him.
            his = {key: row for key, row in before.items() if row[5] == enemy.name}
            before.update({key: (self.friendly.name, *row[1:]) for key, row in his.items()})
            self.assertEqual(self.shown(), before, enemy.name)
            self.assertEqual(fight.title, self.fight.title)

    def test_a_registered_ally_brings_his_whole_alliance(self):
        """Only smartbombs and shared kills tie Baba Yagas to us."""
        self.register(FakeEsi(), pilots(self.fight, corporation_ticker="YAGAS").first().name)
        for killmails in (True, False):
            if not killmails:
                self.fight.fight_killmails.all().delete()
            rebuild.mark_stale([self.pk])
            fight = self.rebuild(self.fight)
            self.assertEqual(orders(fight, corporation_ticker="YAGAS"), {0}, killmails)
            self.assertEqual(orders(fight, alliance_ticker="-PS-"), {1}, killmails)

    def test_a_registered_enemy_can_be_moved(self):
        enemy = pilots(self.fight, alliance_ticker="-PS-").first()
        self.register(FakeEsi(), enemy.name)
        rebuild.mark_stale([self.pk])
        registered = {**self.before, enemy.name: 0}
        fight = self.rebuild(self.fight)
        self.assertEqual(where(fight), registered)
        group = curation.side_groups(fight)[self.enemies]
        self.assertEqual((len(group.pilots), group.side_names), (29, "Friendly, Hostile"))
        self.assertEqual(where(self.move(fight, [enemy.key], self.hostile)), self.before)
        self.assertEqual(where(self.move(fight, [enemy.key], "auto")), registered)
        # A move of his group takes him along.
        for side, order in ((self.hostile, 1), (0, None), (self.friendly, 0)):
            fight = self.move(fight, [self.enemies], side)
            self.assertEqual(orders(fight, alliance_ticker="-PS-"), {order})
        self.assertEqual(where(self.move(fight, [self.enemies], "auto")), registered)


class RegisteredEnemyTest(SidesTestCase):
    """A small fight against OLDC, where one more pilot on our side makes a difference."""

    FOES = {f"Zulu_{i}": "OLDC" for i in range(8)}

    def test_the_fight_is_still_named_after_the_two_sides(self):
        for foes in (["Zulu 0", "Zulu 1"], ["Zulu 0"]):
            Fight.objects.all().delete()
            CombatLog.objects.all().delete()
            with offline(), esi(**self.FOES).patched() as fake:
                self.register(fake, "Zulu 0")
                fight = self.upload("Pilot 001", *[f"{foe}[OLDC](Rifter)" for foe in foes])
            self.assertEqual(where(fight), {"Pilot 001": 0, "Zulu 0": 0, **dict.fromkeys(foes[1:], 1)})
            self.assertIn("— WEFEW vs " + ("OLDA" if foes[1:] else "Unknown"), fight.title)

    def test_an_excluded_log_does_not_tell_who_we_are(self):
        """One registered pilot with a log on each side: they are only told apart once one of the logs is excluded."""
        with mock.patch.dict(LISTENERS, {"Zulu 0": 95000001}), offline(), esi(**self.FOES).patched() as fake:
            self.register(fake, "Zulu 0")
            self.upload("Zulu 0", "Pilot 001[FFEW](Rifter)")
            fight = self.upload("Pilot 001", "Zulu 0[OLDC](Rifter)", "Zulu 1[OLDC](Rifter)")
            self.assertEqual(where(fight), {"Pilot 001": 0, "Zulu 0": 0, "Zulu 1": 0})
            log = CombatLog.objects.get(listener_name="Zulu 0")
            self.edit(fight, "exclude", log=log.pk)
            fight = self.rebuild(fight)
        self.assertEqual(where(fight), {"Pilot 001": 0, "Zulu 0": 0, "Zulu 1": 1})

    def test_the_enemys_other_kills_stay_out(self):
        """Two of them killed somebody elsewhere, a minute before our fight began."""
        friends = {f"Friend_{i}": "FFEW" for i in range(6)}
        fake = esi(**self.FOES, **friends)
        ids = {name: pilot["id"] for name, pilot in fake.data["characters"].items()}

        def kill(killmail_id, minutes, system, victim, *attackers):
            when = fight.start_at + timedelta(minutes=minutes)
            return {
                "killmail_id": killmail_id,
                "killmail_time": f"{when:%Y-%m-%dT%H:%M:%SZ}",
                "solar_system_id": system,
                "victim": {"character_id": victim, "ship_type_id": 587},
                "attackers": [{"character_id": ids[name], "damage_done": 1} for name in attackers],
                "zkb": {"hash": "x"},
            }

        def get(path):
            entity, entity_id = path.split("/")[:2]
            theirs = entity == "allianceID" and entity_id == "99000001" or path.startswith("corporationID/98000001")
            found = [km for km in kills if theirs or km["killmail_id"] == 1]
            return found if "/page/1" in path else []

        labels = [f"{name.replace('_', ' ')}[{ticker}](Rifter)" for name, ticker in {**friends, **self.FOES}.items()]
        linked = []
        for registered in (False, True):
            Fight.objects.all().delete()
            CombatLog.objects.all().delete()
            with offline(), fake.patched():
                if registered:
                    self.register(fake, "Zulu 0")
                fight = self.upload("Pilot 001", *labels)
            self.assertEqual(where(fight)["Zulu 0"], 0 if registered else 1)
            kills = [kill(1, 5, 31000001, ids["Zulu 1"], "Pilot 001", "Friend 1")]
            kills += [kill(i, -1, 31000002, 7000 + i, "Zulu 2", "Zulu 3") for i in (2, 3)]
            with fake.patched(), mock.patch("fightlog.services.zkb.zkb_get", get):
                zkb.link_fight(fight, now=FIGHT_DAY_AFTER)
            linked.append((fight.system_id, list(fight.fight_killmails.values_list("killmail_id", "role"))))
        self.assertEqual(linked, [(31000001, [(1, "core")])] * 2)

    def test_a_listed_corporation_is_asked_about_and_its_alliance_is_not(self):
        FriendlyEntity.objects.create(entity_type="corporation", entity_id=98000002, ticker="NEWC", name="NEWC Inc")
        with offline(), esi(Ally="NEWC", Other="MATE", Other_Two="MATE").patched():
            fight = self.upload("Pilot 001", "Ally[NEWC](Rifter)", "Other[MATE](Rifter)", "Other Two[MATE](Rifter)")
        seeds = [seed for seed in zkb._seed_entities(fight) if seed[0] != "character"]
        ours = [("alliance", WEFEW_ALLIANCE), ("corporation", FFEW_CORP), ("corporation", 98000002)]
        self.assertCountEqual(seeds, ours)


class LaterUploadTest(SidesTestCase):
    def test_a_moved_group_covers_pilots_who_turn_up_later(self):
        with offline():
            ingest_fixture(self.user, FIVE_LOGS[1:2])
            fight = Fight.objects.get()
            self.assertEqual(where(fight, alliance_ticker="BIDON"), {"Pilot 003": None})
            self.move(fight, ["g:a:99015283"], fight.sides.get(order=0))
            ingest_fixture(self.user, FIVE_LOGS[:1])
        fight = Fight.objects.get()
        self.assertEqual(where(fight, alliance_ticker="BIDON"), {"Pilot 003": 0, "Pilot 045": 0})
        self.assertEqual(len(where(fight, side_source="manual")), 2)

    def test_a_group_moved_by_its_ticker_stays_moved_once_esi_knows_it(self):
        with offline(), esi_down():
            fight = self.upload("Pilot 001", "Enemy X[NEWC](Rifter)", "Enemy Y[MATE](Rifter)")
            self.assertEqual(where(fight)["Enemy X"], 1)
            fight = self.move(fight, ["g:ct:NEWC"], 0)
            self.assertEqual(where(fight), {"Pilot 001": 0, "Enemy X": None, "Enemy Y": 1})
        with offline(), esi(Enemy_X="NEWC", Enemy_Y="MATE", Enemy_Z="NEWC").patched():
            fight = self.upload("Pilot 006", "Enemy X[NEWC](Rifter)", "Enemy Z[NEWC](Rifter)")
            self.assertEqual(set(curation.side_groups(fight)), {f"g:a:{WEFEW_ALLIANCE}", "g:a:99000002"})
            sides = {"Pilot 001": 0, "Pilot 006": 0, "Enemy X": None, "Enemy Z": None, "Enemy Y": 1}
            self.assertEqual(where(fight), sides)
            # Now moved as an alliance: the older move under the ticker is replaced.
            fight = self.move(fight, ["g:a:99000002"], fight.sides.get(order=1))
            self.assertEqual(where(fight), {**sides, "Enemy X": 1, "Enemy Z": 1})
            self.assertEqual(set(SideOverride.objects.values_list("side__order", flat=True)), {1})


class AllianceChangeTest(SidesTestCase):
    """After the fight, the enemy corporation OLDC goes from OLDA to NEWA. The fight is rebuilt later."""

    FOES = {"Foe": "OLDC", "Foe_Two": "OLDC"}
    NOW_IN_NEWA = {"OLDC": (98000001, 99000002, "NEWA")}

    def setUp(self):
        super().setUp()
        with days_later(0, **self.FOES):
            self.fight = self.upload("Pilot 001", "Foe[OLDC](Rifter)", "Foe Two[OLDC](Rifter)")
        self.assertEqual(self.placed(self.fight), (1, 1))

    def placed(self, fight: Fight) -> tuple:
        sides = where(fight)
        self.assertEqual(sides["Pilot 001"], 0)
        return sides["Foe"], sides["Foe Two"]

    def rebuilt_after(self, days: int) -> Fight:
        with days_later(days, self.NOW_IN_NEWA, **self.FOES):
            rebuild.mark_stale([self.fight.pk])
            return self.rebuild(self.fight)

    def test_the_fight_keeps_the_alliance_from_its_own_day(self):
        FriendlyEntity.objects.create(entity_type="alliance", entity_id=99000002, ticker="NEWA", name="NEWA Alliance")
        fight = self.rebuilt_after(8)
        self.assertEqual(self.placed(fight), (1, 1))
        self.assertIn("WEFEW vs OLDA", fight.title)

    def check_move(self, side, order: int | None):
        with days_later(0, **self.FOES):
            self.assertEqual(self.placed(self.move(self.fight, ["g:a:99000001"], side)), (order, order))
        fight = self.rebuilt_after(31)
        self.assertEqual(self.placed(fight), (order, order))
        foes = pilots(fight, name__startswith="Foe")
        self.assertEqual(set(foes.values_list("alliance_ticker", flat=True)), {"NEWA"})
        with days_later(31, self.NOW_IN_NEWA, **self.FOES):
            self.assertEqual(self.placed(self.move(fight, ["g:a:99000002"], "auto")), (1, 1))

    def test_a_group_moved_to_unknown_stays_there(self):
        self.check_move(0, None)

    def test_a_group_moved_to_our_side_stays_there(self):
        self.check_move(self.fight.sides.get(order=0), 0)

    def test_a_moved_group_stays_there_when_it_is_listed_as_an_ally(self):
        with days_later(0, **self.FOES):
            self.move(self.fight, ["g:a:99000001"], 0)
            FriendlyEntity.objects.create(entity_type="corporation", entity_id=98000001, ticker="OLDC", name="OLDC Inc")
            rebuild.mark_stale([self.fight.pk])
            self.assertEqual(self.placed(self.rebuild(self.fight)), (None, None))


class NoAllianceTest(SidesTestCase):
    """The enemy corporation THRD is in no alliance, as its killmails show. Later it joins ours."""

    def test_a_killmail_without_an_alliance_counts_too(self):
        foes = {"Foe": "THRD", "Foe_Two": "THRD"}
        with days_later(0, **foes) as fake:
            fight = self.upload("Pilot 001", "Foe[THRD](Rifter)", "Foe Two[THRD](Rifter)")
            foe = fake.data["characters"]["Foe"]["id"]
            kill = {
                "killmail_id": 1,
                "killmail_time": f"{fight.start_at:%Y-%m-%dT%H:%M:%SZ}",
                "solar_system_id": 31000001,
                "victim": {"character_id": foe, "corporation_id": 98000004, "ship_type_id": 587},
                "attackers": [{"character_id": LISTENERS["Pilot 001"], "corporation_id": FFEW_CORP}],
                "zkb": {"hash": "x", "totalValue": 1},
            }
            FightKillmail.objects.create(fight=fight, killmail=zkb.save_killmail(kill), role="core")
        with days_later(31, {"THRD": (98000004, WEFEW_ALLIANCE, "WEFEW")}, **foes):
            rebuild.mark_stale([fight.pk])
            fight = self.rebuild(fight)
        self.assertEqual(where(fight), {"Pilot 001": 0, "Foe": 1, "Foe Two": 1})
        self.assertIn("vs THRD", fight.title)


class ThirdPartyMoveTest(SidesTestCase):
    """Pilot 001 fights NEWC (with MATE) and THRD, who fight each other."""

    def setUp(self):
        super().setUp()
        self.esi = esi(Foe="OLDC", Foe_Two="OLDC", Friend="NEWC", Third="THRD", Third_Two="THRD")
        with offline(), self.esi.patched():
            self.upload("Pilot 001", "Foe[OLDC](Rifter)", "Friend[NEWC](Rifter)", "Third Two[THRD](Rifter)")
            self.fight = self.upload("Third", "Foe[OLDC](Rifter)", "Foe Two[OLDC](Rifter)")
        self.before = where(self.fight)
        sides = {"Pilot 001": 0, "Foe": 1, "Foe Two": 1, "Friend": 1, "Third": 2, "Third Two": 2}
        self.assertEqual(self.before, sides)

    def rebuild(self, fight: Fight) -> Fight:
        with offline(), self.esi.patched():
            return super().rebuild(fight)

    def check(self, keys: list[str], order: int, expected: dict):
        fight = self.fight
        for _ in range(3):  # the rebuild after the move, and later ones
            fight = self.move(fight, keys, fight.sides.get(order=order))
            self.assertEqual(where(fight), expected, keys)
        self.edit(fight, "side", keys=keys, side="auto")
        self.assertEqual(where(self.rebuild(fight)), self.before)

    def test_a_third_party_moved_to_the_enemy_joins_them(self):
        joined = {**self.before, "Third": 1, "Third Two": 1}
        self.check(["p:Third", "p:Third Two"], 1, joined)
        self.check(["g:c:98000004"], 1, joined)

    def test_a_group_moved_to_the_third_party_goes_alone(self):
        self.check(["p:Friend"], 2, {**self.before, "Friend": 2})
        self.check(["g:a:99000002"], 2, {**self.before, "Friend": 2})

    def test_named_sides_keep_their_pilots_when_one_is_emptied(self):
        for order, name in ((1, "Goons"), (2, "Pirates")):
            curation.rename_side(self.fight.sides.get(order=order), name, self.user)
        gone = ["g:a:99000001", "g:a:99000002"]
        for side, order in ((0, None), (self.fight.sides.get(order=0), 0)):
            fight = self.move(self.fight, gone, side)
            for _ in range(2):
                self.assertEqual({p.side.name for p in pilots(fight, corporation_ticker="THRD")}, {"Pirates"})
                self.assertEqual(orders(fight, name__in=["Foe", "Foe Two", "Friend"]), {order})
                self.assertIn("vs THRD", fight.title)
                rebuild.mark_stale([fight.pk])
                fight = self.rebuild(fight)

    def test_a_name_goes_to_nobody_else_when_only_one_side_has_one(self):
        curation.rename_side(self.fight.sides.get(order=1), "Goons", self.user)
        gone = ["g:a:99000001", "g:a:99000002"]
        for side in (0, self.fight.sides.get(order=0)):
            fight = self.move(self.fight, gone, side)
            self.assertEqual(orders(fight, corporation_ticker="THRD"), {2})
            self.assertEqual(where(self.move(fight, gone, "auto")), self.before)


class PinTest(TestCase):
    """Moves in the side guess itself."""

    PARTIES = {
        "p:us": Party("p:us", corp_ticker="US", aa_owned=True),
        "p:us2": Party("p:us2", corp_ticker="US"),
        "p:foe": Party("p:foe", corp_ticker="FOE"),
        "p:foe2": Party("p:foe2", corp_ticker="FOE"),
        "p:logi": Party("p:logi", corp_ticker="LOGI"),
        "p:third": Party("p:third", corp_ticker="THRD"),
        "p:quiet": Party("p:quiet", corp_ticker="QT"),
    }
    HOSTILE = Counter({("p:us", "p:foe"): 20, ("p:us", "p:logi"): 9, ("p:us", "p:third"): 9, ("p:third", "p:foe"): 9})
    FRIENDLY = Counter({("p:logi", "p:foe"): 10})
    SHOWN = {"p:us": 0, "p:us2": 0, "p:foe": 1, "p:foe2": 1, "p:logi": 1, "p:third": 2}

    def guess(self, pinned=None, hostile=HOSTILE, friendly=FRIENDLY, killmails=(), **kwargs):
        kwargs.setdefault("shown", self.SHOWN)
        result = guess_sides(self.PARTIES, hostile, friendly, Counter(), [], killmails, set(), pinned=pinned, **kwargs)
        return {key[2:]: result.side_of(key) for key in self.PARTIES}

    def test_without_moves(self):
        guessed = {"us": 0, "us2": 0, "foe": 1, "foe2": 1, "logi": 1, "third": 2, "quiet": None}
        self.assertEqual(self.guess(), guessed)
        self.assertEqual(self.guess(shown={}), guessed)

    def test_one_moved_pilot_is_not_the_group(self):
        self.assertEqual(self.guess({"p:foe": 0}), self.guess())
        self.assertEqual(self.guess({"p:us": 1}), self.guess())
        self.assertEqual(self.guess({"p:foe": 0, "p:foe2": 2}), self.guess())

    def test_all_pilots_moved_to_one_side_are_the_group(self):
        self.assertEqual(self.guess({"p:foe": 2, "p:foe2": 2}), {**self.guess(), "foe": 2, "foe2": 2})
        self.assertEqual(self.guess({"p:foe": None, "p:foe2": None}), {**self.guess(), "foe": None, "foe2": None})
        # A whole-group move stands even when one of its pilots went elsewhere.
        self.assertEqual(self.guess({"g:ct:FOE": 2, "p:foe": 0}), {**self.guess(), "foe": 2, "foe2": 2})

    def test_moving_a_group_between_hostile_sides_moves_nobody_else(self):
        for shown in (self.SHOWN, {}):
            for group, pilot in (("LOGI", "logi"), ("THRD", "third")):
                for side in (1, 2, 5):
                    moved = self.guess({f"g:ct:{group}": side}, shown=shown)
                    others = {k: v for k, v in self.guess().items() if k != pilot}
                    self.assertEqual(moved, {**others, pilot: side}, (group, side, bool(shown)))

    def test_a_side_somebody_was_moved_to_keeps_its_number(self):
        """Two more groups on the third party's side make it the larger one."""
        parties = dict(self.PARTIES)
        hostile, friendly = Counter(self.HOSTILE), Counter(self.FRIENDLY)
        for name in ("new1", "new2"):
            parties[f"p:{name}"] = Party(f"p:{name}", corp_ticker=name)
            hostile[("p:foe", f"p:{name}")] = 9
            friendly[("p:third", f"p:{name}")] = 9
        with mock.patch.object(self, "PARTIES", parties):
            sides = self.guess({"g:ct:QT": 2}, hostile, friendly)
        self.assertEqual({k for k, v in sides.items() if v == 2}, {"quiet", "third", "new1", "new2"})
        self.assertEqual({k for k, v in sides.items() if v == 1}, {"foe", "foe2", "logi"})

    def test_nobody_new_joins_a_group_moved_to_an_empty_side(self):
        shown = {k: v for k, v in self.SHOWN.items() if k != "p:third"}
        sides = self.guess({"g:ct:QT": 2}, shown=shown)
        self.assertEqual((sides["quiet"], sides["foe"], sides["third"]), (2, 1, 3))

    def test_our_own_group_moved_away_is_no_longer_ours(self):
        """A registered spy made the enemy friendly; a curator moves the enemy back."""
        parties = {**self.PARTIES, "p:foe2": Party("p:foe2", corp_ticker="FOE", aa_owned=True)}
        killmails = [KillmailEvidence("p:us", [("p:foe", 0.5, False), ("p:logi", 0.5, False)])]
        with mock.patch.object(self, "PARTIES", parties):
            self.assertEqual(self.guess(shown={})["foe"], 0)
            sides = self.guess({"g:ct:FOE": 1}, killmails=killmails, shown={"p:us": 0, "p:foe": 0, "p:foe2": 0})
        self.assertEqual((sides["us"], sides["foe"], sides["foe2"], sides["logi"]), (0, 1, 1, 1))

    def test_a_friend_moved_to_the_enemy_goes_alone(self):
        """Quiet is with us only because Logi, who is, repaired him."""
        friendly = Counter({("p:us", "p:logi"): 5, ("p:logi", "p:quiet"): 5})
        hostile = Counter({("p:us", "p:foe"): 20})
        before = self.guess({}, hostile, friendly, shown={})
        self.assertEqual((before["logi"], before["quiet"], before["foe"]), (0, 0, 1))
        for side in (1, 2):
            sides = self.guess(
                {"g:ct:LOGI": side}, hostile, friendly, shown={f"p:{k}": v for k, v in before.items() if v is not None}
            )
            self.assertEqual(sides, {**before, "logi": side})

    def test_a_group_all_of_whose_pilots_were_moved_on_is_where_they_are(self):
        pilots_only = {"p:foe": 1, "p:foe2": 1}
        self.assertEqual(self.guess({"g:ct:FOE": 0, **pilots_only}), self.guess(pilots_only))

    def test_a_group_placed_by_hand_places_those_tied_only_to_it(self):
        friendly = Counter({("p:logi", "p:quiet"): 5})
        hostile = Counter({("p:us", "p:foe"): 20})
        self.assertIsNone(self.guess({}, hostile, friendly)["logi"])
        sides = self.guess({"g:ct:QT": 1}, hostile, friendly)
        self.assertEqual((sides["foe"], sides["quiet"], sides["logi"]), (1, 1, 1))
        sides = self.guess({"g:ct:QT": 0}, hostile, friendly)
        self.assertEqual((sides["foe"], sides["quiet"], sides["logi"]), (1, 0, 0))

    def test_the_names_a_group_goes_by(self):
        party = Party("p:x", 1, "ONE", 10, "TEN")
        self.assertEqual((party.group, party.home), ("a:10", "a:10"))
        self.assertEqual(party.names, ["a:10", "at:TEN", "c:1", "ct:ONE"])
        self.assertEqual(Party("p:x").names, ["i:p:x"])
        moves = {"g:ct:ONE": 1, "g:a:10": 2}
        self.assertEqual(sides.move_for(party, moves), "g:a:10")
        self.assertEqual(sides.move_for(party, {**moves, "p:x": 3}), "p:x")
        ally = sides.make_party("p:x", 1, "ONE", 10, "TEN", {"c:1"})
        self.assertEqual((ally.group, sides.move_for(ally, {"g:a:10": 2})), ("c:1", None))
        self.assertEqual((ally.names, ally.home), (["c:1", "ct:ONE"], "a:10"))


class OwnedGroupsTest(TestCase):
    """Which groups come to our side with their registered pilots, in the side guess itself."""

    def guess(self, groups: dict[str, str], shots=(), reps=(), kills=(), allies=(), moves=None) -> dict[str, list]:
        """Group → side of each of its pilots. ``groups`` has a character per pilot: L is registered and uploaded a
        log, + is registered, - is not. ``shots`` and ``reps``: (group, group) → events between their last pilots.
        ``kills``: (victim's group, attackers' groups)."""
        parties = {}
        for name, members in groups.items():
            for i, who in enumerate(members):
                parties[f"p:{name}{i}"] = Party(
                    f"p:{name}{i}", corp_ticker=name, aa_owned=who != "-", has_log=who == "L"
                )

        def last(name):
            return f"p:{name}{len(groups[name]) - 1}"

        shots, reps = (Counter({(last(a), last(b)): n for (a, b), n in dict(e).items()}) for e in (shots, reps))
        killmails = [
            KillmailEvidence(last(victim), [(last(name), 1 / len(attackers), False) for name in attackers])
            for victim, attackers in kills
        ]
        allies, moves = {f"ct:{name}" for name in allies}, moves or {}
        results = []
        for keys in (list(parties), list(reversed(parties))):
            some = {key: parties[key] for key in keys}
            self.result = guess_sides(some, shots, reps, Counter(), [], killmails, allies, pinned=moves)
            results.append(
                {name: [self.result.side_of(f"p:{name}{i}") for i in range(len(groups[name]))] for name in groups}
            )
        self.assertEqual(*results)
        return results[0]

    def test_one_registered_enemy_is_friendly_alone(self):
        sides_of = self.guess({"US": "L+-", "FOE": "-+-", "PAL": "-"}, {("US", "FOE"): 20}, {("PAL", "FOE"): 5})
        self.assertEqual(sides_of, {"US": [0, 0, 0], "FOE": [1, 0, 1], "PAL": [1]})
        self.assertEqual(self.result.apart, {"p:FOE1": "ct:FOE"})
        self.assertEqual(self.result.confidence[self.result.group_of["p:FOE1"]], 1.0)
        self.assertEqual(self.result.confidence["ct:FOE"], 1.0)
        self.assertEqual(self.result.hints, {})

    def test_groups_that_fought_beside_us_come_along(self):
        groups = {"US": "L+-", "PAL": "+--", "FOE": "-"}
        together = {"US": [0, 0, 0], "PAL": [0, 0, 0], "FOE": [1]}
        kills = [("FOE", ("US", "PAL"))] * 2
        for case in (
            {},  # nothing between the two
            {"shots": {("US", "PAL"): 2}},  # stray hits
            {"shots": {("US", "PAL"): 30}, "reps": {("PAL", "US"): 15}},
            {"shots": {("US", "PAL"): 25}, "kills": kills},  # a duel, but they killed the enemy together
        ):
            case["shots"] = {("US", "FOE"): 20, **case.get("shots", {})}
            self.assertEqual(self.guess(groups, **case), together, case)
        for case in (
            {"shots": {("US", "PAL"): 3}},
            {"shots": {("US", "PAL"): 31}, "reps": {("PAL", "US"): 15}},
            {"shots": {("US", "PAL"): 31}, "kills": kills},
        ):
            case["shots"][("US", "FOE")] = 20
            pal = self.guess(groups, **case)["PAL"]
            self.assertEqual((pal[0], 0 in pal[1:]), (0, False), case)

    def test_who_we_are(self):
        """The most registered pilots, then the most of them with a log. No name or order decides."""
        for us, foe in (("AAA", "ZZZ"), ("ZZZ", "AAA")):
            shots = {(us, foe): 20}
            for ours, theirs in (("++-", "+--"), ("++-", "L--"), ("L+", "++--"), ("LL-", "L+-")):
                sides_of = self.guess({us: ours, foe: theirs}, shots)
                self.assertEqual(set(sides_of[us]), {0}, (us, ours, theirs))
                expected = [1 if who == "-" else 0 for who in theirs]
                self.assertEqual(sides_of[foe], expected, (us, ours, theirs))
            # Nothing tells who we are: nobody is thrown out.
            for ours, theirs in (("L-", "L---"), ("++", "++-")):
                sides_of = self.guess({us: ours, foe: theirs}, shots)
                self.assertEqual(set(sides_of[us] + sides_of[foe]), {0}, (us, ours, theirs))

    def test_the_group_closest_to_us_goes_first(self):
        """The enemy never touched us, only our friends, and has more registered pilots than they do."""
        groups = {"US": "LL+-", "FOE": "++-", "PAL": "+-"}
        sides_of = self.guess(groups, {("PAL", "FOE"): 30, ("US", "PAL"): 1}, {("PAL", "US"): 5})
        self.assertEqual(sides_of, {"US": [0] * 4, "FOE": [0, 0, 1], "PAL": [0, 0]})

    def test_allies_are_friendly_and_no_measure(self):
        """We once shot an ally a lot. That throws out neither them nor us, nor somebody else who shot them."""
        shots = {("US", "ALLY"): 50, ("THIRD", "ALLY"): 50, ("US", "FOE"): 20}
        for ally in ("--", "+-"):
            groups = {"US": "L+-", "ALLY": ally, "THIRD": "+-", "FOE": "-"}
            sides_of = self.guess(groups, shots, allies=["ALLY"])
            self.assertEqual(sides_of, {"US": [0, 0, 0], "ALLY": [0, 0], "THIRD": [0, 0], "FOE": [1]})
        # We can be listed ourselves.
        self.assertEqual(self.guess({"US": "L+-", "FOE": "+-"}, {("US", "FOE"): 9}, allies=["US"])["FOE"], [0, 1])

    def test_a_curator_decides(self):
        groups, shots = {"US": "L+-", "FOE": "+-"}, {("US", "FOE"): 20}
        for side in (0, 1, 2, None):
            sides_of = self.guess(groups, shots, moves={"g:ct:FOE": side})
            self.assertEqual(sides_of, {"US": [0, 0, 0], "FOE": [side, side]})
            self.assertEqual(self.result.apart, {})
        # A group moved to our side is no measure either.
        groups["THIRD"] = "+-"
        sides_of = self.guess(groups, {**shots, ("THIRD", "FOE"): 20}, moves={"g:ct:FOE": 0})
        self.assertEqual(sides_of["THIRD"], [0, 0])

    def test_a_wrong_guess_who_we_are_is_corrected_by_one_move(self):
        groups, shots = {"US": "L-", "FOE": "++-"}, {("US", "FOE"): 20}
        self.assertEqual(self.guess(groups, shots), {"US": [0, 1], "FOE": [0, 0, 0]})
        self.assertEqual(self.guess(groups, shots, moves={"g:ct:FOE": 1}), {"US": [0, 0], "FOE": [1, 1, 1]})
        self.assertEqual(self.guess(groups, shots, moves={"g:ct:FOE": None}), {"US": [0, 0], "FOE": [None] * 3})
        self.assertEqual(self.guess(groups, shots, moves={"g:ct:US": 0})["US"], [0, 0])
