"""Parser: markup, labels, line formats, classification, context and the corpus shapes."""

import gzip
import re
from html import escape
from io import StringIO
from unittest import TestCase, mock

from django.core.cache import cache
from django.core.files.uploadedfile import SimpleUploadedFile
from django.core.management import call_command
from django.test import TestCase as DjangoTestCase
from django.urls import reverse

from fightlog.analysis.engagements import build_store, is_pvp
from fightlog.catalog import LEGACY_NAMES, load_catalog
from fightlog.models import CombatLog, Fight, Participant
from fightlog.parser import (
    UNREADABLE_LABELS,
    ActorKind,
    ContextKind,
    Flag,
    Kind,
    Quality,
    parse_filename,
    parse_log,
    read_header,
)
from fightlog.parser.labels import (
    UNKNOWN_TYPE,
    LabelTemplate,
    parse_damage_label,
    parse_overview_label,
    tokenize_overview,
)
from fightlog.parser.markup import clean, leading_color, normalize_ws, showinfo_links
from fightlog.parser.patterns import match_combat, skeleton, split_damage_body, split_last_dash, split_tackle
from fightlog.services import analysis

from .utils import FIXTURES, make_user, offline

CATALOG = load_catalog()
HEADER = (
    "------------------------------------------------------------\n"
    "  Gamelog\n  Listener: Pilot Listener\n  Session Started: 2026.10.25 19:51:45\n"
    "------------------------------------------------------------\n"
)

DMG_OUT = (
    "<color=0xff00ffff><b>{n}</b> <color=0x77ffffff><font size=10>to</font> <b><color=0xffffffff>{label}</b>"
    "<font size=10><color=0x77ffffff> - {weapon} - {q}"
)
DMG_IN = (
    "<color=0xffcc0000><b>{n}</b> <color=0x77ffffff><font size=10>from</font> <b><color=0xffffffff>{label}</b>"
    "<font size=10><color=0x77ffffff> - {weapon} - {q}"
)
REP_IN = (
    "<color=0xffccff66><b>{n}</b><color=0x77ffffff><font size=10> remote shield boosted by </font><b>"
    "<color=0xffffffff><font size=12><color=0xFFFFB900> <u><b>{label}</b></u></color></font> </b>"
    "<color=0x77ffffff><font size=10> - {module}</font>"
)
NEUT = (
    "<color={color}><b>{n} GJ</b><color=0x77ffffff><font size=10> energy neutralized </font><b>"
    "<color=0xffffffff><font size=12><color=0xFFFFB900> <u><b>{label}</b></u></color></font> </b>"
    "<color=0x77ffffff><font size=10> - {module}</font>"
)
MISS_OUT = "Your group of {weapon} misses {name} completely - {weapon}"
TACKLE = (
    "<color=0xffffffff><b>Warp scramble attempt</b> <color=0x77ffffff><font size=10>from</font> "
    "<color=0xffffffff><b><font size=12><color=0xFFFFB900> <u><b>{src}</b></u></color></font> </b> "
    "<color=0x77ffffff><font size=10>to <b><color=0xffffffff></font>{tgt}"
)


NEW_SHIP = UNKNOWN_TYPE.format("Newship")


def log_text(*messages, kind="combat", start="2026.10.25 20:19:"):
    lines = [HEADER]
    for i, msg in enumerate(messages):
        if isinstance(msg, tuple):
            kind_i, msg = msg
        else:
            kind_i = kind
        lines.append(f"[ {start}{i % 60:02d} ] ({kind_i}) {msg}\n")
    return "".join(lines).encode("utf-8")


class MarkupTest(TestCase):
    def test_clean_strips_tags_then_decodes_entities(self):
        msg = "<b>Loki &lt;SPORK&gt;[SLAPD] PilotCharlie </b><font size=10>to</font> you!"
        self.assertEqual(clean(msg), "Loki <SPORK>[SLAPD] PilotCharlie to you!")

    def test_whitespace_inside_brackets_survives(self):
        self.assertEqual(normalize_ws("Rifter   [J  H]   pilotdelta"), "Rifter [J  H] pilotdelta")

    def test_leading_color_and_showinfo(self):
        msg = '<color=0xFF7FFFFF>x <a href="showinfo:1379//2120273592">Pilot A</a> wants you'
        self.assertEqual(leading_color(msg), "0xff7fffff")
        self.assertEqual(showinfo_links(msg), [(1379, 2120273592, "Pilot A")])
        self.assertIsNone(leading_color("plain"))


class DamageLabelTest(TestCase):
    def test_pilot(self):
        a = parse_damage_label("Pilot Kilo I[IMBCN](Cenotaph)", CATALOG)
        self.assertEqual((a.kind, a.name, a.corp, a.ship), (ActorKind.PILOT, "Pilot Kilo I", "IMBCN", "Cenotaph"))

    def test_capsule_with_dashes(self):
        a = parse_damage_label("Pilot Lima[GANCN](Capsule - Genolution 'Auroral' 197-variant)", CATALOG)
        self.assertEqual(a.kind, ActorKind.PILOT)

    def test_charge_drone_structure(self):
        self.assertEqual(
            parse_damage_label(
                "Advanced Heavy Assault Missile[IMBCN](Scourge Rage Heavy Assault Missile)", CATALOG
            ).kind,
            ActorKind.CHARGE,
        )
        self.assertEqual(parse_damage_label("Hornet EC-N[IMBCN](Hornet EC-N)", CATALOG).kind, ActorKind.DRONE)
        self.assertEqual(parse_damage_label("Warrior II[X](Warrior II)", CATALOG).kind, ActorKind.DRONE)
        s = parse_damage_label("KZFV-4 » RNM-Y6 - Our Bridge[SL0W.](Ansiblex Jump Gate)", CATALOG)
        self.assertEqual((s.kind, s.name), (ActorKind.STRUCTURE, "KZFV-4 » RNM-Y6 - Our Bridge"))
        c = parse_damage_label("Customs Office (Deltole X) [Sons of Black Rise][SOBR.](Customs Office)", CATALOG)
        self.assertEqual((c.kind, c.corp), (ActorKind.STRUCTURE, "SOBR."))

    def test_unknown_type_with_other_name_is_a_pilot_in_a_new_hull(self):
        self.assertEqual(parse_damage_label("Someone[ABC](Brand New Hull)", CATALOG).kind, ActorKind.PILOT)

    def test_wrecks_and_containers_are_nobody(self):
        for label in (
            "Bad Guy's Wreck[ABC](Minmatar Advanced Cruiser Wreck)",
            "Loot[ABC](Enormous Freight Container)",
            "Cargo Container[ABC](Cargo Container)",
            "Orca Container[ABC](Orca Container)",  # the catalog has this one, as part of a mission
        ):
            with self.subTest(label):
                self.assertEqual(parse_damage_label(label, CATALOG).kind, ActorKind.UNKNOWN)

    def test_bare(self):
        a = parse_damage_label("Centii Plague", CATALOG)
        self.assertEqual((a.kind, a.name), (ActorKind.UNKNOWN, "Centii Plague"))


class OverviewLabelTest(TestCase):
    def parse(self, text, template=None):
        return parse_overview_label(tokenize_overview(text, CATALOG), CATALOG, template)

    def test_ship_only(self):
        a = self.parse("Loki")
        self.assertEqual((a.kind, a.ship), (ActorKind.SHIP_ONLY, "Loki"))

    def test_ship_and_bracketed_pilot(self):
        a = self.parse("Ikitursa [Pilot Alfa]")
        self.assertEqual((a.kind, a.name, a.ship), (ActorKind.PILOT, "Pilot Alfa", "Ikitursa"))

    def test_alliance_corp_pilot_with_trailing_dash(self):
        a = self.parse("Augoror [PS] [SLUP] [Pilot Bravo Two] -")
        self.assertEqual((a.name, a.corp, a.alliance), ("Pilot Bravo Two", "SLUP", "PS"))

    def test_one_ticker_defaults_to_corp_and_can_be_learned(self):
        self.assertEqual(self.parse("Basilisk [VI.TA] [PaidProgramming]").corp, "VI.TA")
        template = LabelTemplate()
        template.learn(tokenize_overview("Basilisk [WEFEW] [Pilot A]", CATALOG), {"Pilot A": "FFEW"})
        template.settle()
        a = self.parse("Basilisk [WEFEW] [Pilot B]", template)
        self.assertEqual((a.corp, a.alliance), (None, "WEFEW"))

    def test_stock_label(self):
        a = self.parse("Loki <SPORK>[SLAPD] PilotCharlie")
        self.assertEqual((a.name, a.corp, a.alliance, a.ship), ("PilotCharlie", "SLAPD", "SPORK", "Loki"))
        b = self.parse("Rifter [J  H] pilotdelta")
        self.assertEqual((b.name, b.corp), ("pilotdelta", "J  H"))

    def test_full_label_with_ship_name(self):
        a = self.parse("Brutix Pilotecho98 (HIREV) [-ENIE] - “Shipname”")
        self.assertEqual((a.name, a.corp, a.alliance, a.ship), ("Pilotecho98", "HIREV", "-ENIE", "Brutix"))

    def test_drones_and_structures(self):
        d = self.parse("Acolyte II [BCAUS] [KS88] [Acolyte II] -")
        self.assertEqual((d.kind, d.corp), (ActorKind.DRONE, "KS88"))
        g = self.parse("Garde II Garde II (VNTLO)")
        self.assertEqual((g.kind, g.corp), (ActorKind.DRONE, "VNTLO"))
        s = self.parse("Astrahus [FRT] [AB - Some Citadel]")
        self.assertEqual((s.kind, s.name), (ActorKind.STRUCTURE, "AB - Some Citadel"))
        m = self.parse("Mobile Large Warp Disruptor I [Mobile Large Warp Disruptor I]")
        self.assertEqual(m.kind, ActorKind.STRUCTURE)

    def test_npcs_unknowns_and_empty(self):
        self.assertEqual(self.parse("Guristas Murderer").kind, ActorKind.NPC)
        self.assertEqual(self.parse("Blood Raiders Cruor").kind, ActorKind.UNKNOWN)
        self.assertEqual(self.parse("").kind, ActorKind.EMPTY)
        self.assertEqual(self.parse("-").kind, ActorKind.EMPTY)

    def test_shape(self):
        self.assertEqual(tokenize_overview("Loki <A>[B] C", CATALOG).shape, "S<[b")


class OverviewLayoutTest(TestCase):
    """Overview labels with their fields in another order than usual."""

    PILOTS = [  # pilot, corp, alliance, ship type
        ("Logi Pilot A", "FFEW", "WEFEW", "Oneiros"),
        ("Logi Pilot B", "J  H", None, "Guardian"),
        ("Bob", "SLUP", "PS", "Scythe"),
        ("Pyro 'Boom' Smith", "FFEW", "WEFEW", "Vexor Navy Issue"),
    ]
    LAYOUTS = [
        "{ship} [{pilot}] [{corp}]",
        "[{corp}] {pilot} ({ship})",
        "{pilot} [{corp}] ({ship})",
        "[{alliance}] [{corp}] {pilot} ({ship})",
        "[{pilot}] [{corp}] {ship}",
        "{ship} ({pilot})",
        "{ship} [{corp}] {pilot}",
        "[{ship}] {pilot}",
        "<{alliance}> [{corp}] {pilot} ({ship})",
        "{pilot} <{alliance}> [{corp}] ({ship})",
        "{ship} [{pilot}] <{alliance}> [{corp}]",
        "{ship} [{pilot}] [{corp}] [{alliance}]",
        "[{corp}] {pilot} {ship}",
        "{pilot} [{corp}] {ship}",
        "{ship} - {pilot} - [{corp}]",
    ]

    def label(self, layout, pilot, corp, alliance, ship):
        if not alliance:
            layout = re.sub(r"\S\{alliance\}\S", "", layout)
        return " ".join(layout.format(pilot=pilot, corp="@", alliance=alliance, ship=ship).split()).replace("@", corp)

    def parse(self, *labels, damage=()):
        """A log in which every label reps the listener once, after hits from the pilots in ``damage``."""
        hits = [DMG_IN.format(n=99, label=label, weapon="425mm AutoCannon II", q="Hits") for label in damage]
        module = "Large Remote Armor Repairer II"
        reps = [REP_IN.format(n=240, label=escape(label, quote=False), module=module) for label in labels]
        return parse_log(log_text(*hits, *reps), CATALOG)

    def read(self, *labels, damage=()):
        """Who each label names: (pilot, corp, alliance, ship)."""
        events = self.parse(*labels, damage=damage).events[len(damage) :]
        self.assertEqual({e.src.kind for e in events}, {ActorKind.PILOT})
        return [(e.src.name, e.src.corp, e.src.alliance, e.src.ship) for e in events]

    def test_every_order_and_bracket_works(self):
        for layout in self.LAYOUTS:
            for suffix in ("", " -", " - “My [Best] Boat”", ' "Boat"'):
                with self.subTest(layout=layout, suffix=suffix):
                    if suffix == ' "Boat"' and layout[-1] == "}":
                        continue  # needs a dash after bare text, where quotes can be part of a name
                    labels = [self.label(layout, *pilot) + suffix for pilot in self.PILOTS]
                    expected = [
                        (
                            pilot,
                            corp if "{corp}" in layout else None,
                            alliance if "{alliance}" in layout else None,
                            ship,
                        )
                        for pilot, corp, alliance, ship in self.PILOTS
                    ]
                    self.assertEqual(self.read(*labels), expected)
                    self.assertEqual(self.read(*reversed(labels)), expected[::-1])
                    self.assertEqual(dict(self.parse(*labels).warnings), {})

    def test_one_telling_label_is_enough(self):
        """A name longer than a ticker shows where the pilots are, also for the short names."""
        labels = ("Oneiros [Bob] [FFEW]", "Guardian [Logi Pilot A] [FFEW]", "Scythe [Rix] [SLUP]")
        expected = [("Bob", "FFEW"), ("Logi Pilot A", "FFEW"), ("Rix", "SLUP")]
        self.assertEqual([r[:2] for r in self.read(*labels)], expected)

    def test_a_damage_line_shows_where_short_names_are(self):
        labels = ("Oneiros [Bob] [FFEW]", "Scythe [Rix] [SLUP]")
        self.assertEqual([r[:2] for r in self.read(*labels)], [("FFEW", "Bob"), ("SLUP", "Rix")])
        read = self.read(*labels, damage=["Bob[FFEW](Loki)"])
        self.assertEqual([r[:2] for r in read], [("Bob", "FFEW"), ("Rix", "SLUP")])

    def test_a_damage_line_tells_a_pilot_from_a_ship_type(self):
        """Loki and Raven are ship types too."""
        read = self.read("[Raven] Loki", damage=["Loki[ABC](Raven)"])
        self.assertEqual(read, [("Loki", None, None, "Raven")])
        read = self.read("[FFEW] Raven (Loki)", "[FFEW] Logi Pilot A (Oneiros)", damage=["Raven[FFEW](Loki)"])
        self.assertEqual(read[0], ("Raven", "FFEW", None, "Loki"))

    def test_damage_lines_tell_corp_from_alliance(self):
        labels = ("Oneiros [Logi Pilot A] [WEFEW] [FFEW]", "Guardian [Logi Pilot B] [PS] [SLUP]")
        expected = [("Logi Pilot A", "FFEW", "WEFEW", "Oneiros"), ("Logi Pilot B", "SLUP", "PS", "Guardian")]
        self.assertEqual(self.read(*labels, damage=["Logi Pilot A[FFEW](Loki)"]), expected)

    def test_a_known_pilots_corp_corrects_a_usual_layout(self):
        labels = ("Oneiros <FFEW> [WEFEW] Logi Pilot A", "Guardian <SLUP> [PS] Logi Pilot B")
        read = self.read(*labels, damage=["Logi Pilot A[FFEW](Loki)"])
        self.assertEqual([r[:3] for r in read], [("Logi Pilot A", "FFEW", "WEFEW"), ("Logi Pilot B", "SLUP", "PS")])

    def test_a_layout_holds_for_labels_without_an_alliance(self):
        read = self.read("Guardian [Logi Pilot A] [FFEW] [WEFEW]", "Scythe [Rix] [SLUP]")
        self.assertEqual([r[:3] for r in read], [("Logi Pilot A", "FFEW", "WEFEW"), ("Rix", "SLUP", None)])

    def test_a_ticker_outside_brackets_is_a_last_resort(self):
        self.assertEqual(self.read("Bob [FFEW] (Oneiros)"), [("Bob", "FFEW", None, "Oneiros")])

    def test_text_that_cannot_be_a_name_is_not_read_as_one(self):
        for label in (
            "{FFEW} Logi Pilot A (Oneiros)",
            "FFEW | Logi Pilot A (Oneiros)",
            "Logi Pilot A “Boat” (Oneiros)",
        ):
            with self.subTest(label):
                hits = [REP_IN.replace("{label}", "@").format(n=9, module="Rep").replace("@", label)]
                parsed = parse_log(log_text(*hits), CATALOG)
                self.assertEqual([e.src.kind for e in parsed.events], [ActorKind.UNKNOWN])
                self.assertEqual(dict(parsed.warnings), {UNREADABLE_LABELS: 1})

    def test_a_name_with_other_signs_in_a_usual_layout_gives_a_warning(self):
        for label in ("Oneiros {FFEW} Logi Pilot A", "Oneiros | Logi Pilot A [FFEW]", "Oneiros | Logi Pilot A"):
            with self.subTest(label):
                self.assertEqual(dict(self.parse(label).warnings), {UNREADABLE_LABELS: 1})

    def test_one_pilot_named_like_a_ship_does_not_make_a_layout(self):
        labels = [f"[WEFEW] [FFEW] {name}" for name in ("Logi Pilot A", "Logi Pilot B", "Logi Pilot C", "Lone Wolf")]
        parsed = self.parse(*labels)
        self.assertEqual({e.src.kind for e in parsed.events}, {ActorKind.UNKNOWN})
        self.assertEqual(dict(parsed.warnings), {UNREADABLE_LABELS: 4})

    def test_a_structure_whose_name_is_in_quotes(self):
        for name in ("“The Fort”", '"The Fort"'):
            event = self.parse(f"Fortizar <WEFEW> [FFEW] {name}").events[0]
            self.assertEqual((event.src.kind, event.src.name, event.src.corp), (ActorKind.STRUCTURE, name, "FFEW"))

    def test_a_structure_can_have_any_name(self):
        name = "J1234 - Home, sweet home!"
        parsed = self.parse("[FFEW] Logi Pilot A (Oneiros)", f"[FFEW] {name} (Astrahus)")
        structure = parsed.events[1].src
        self.assertEqual((structure.kind, structure.name, structure.corp), (ActorKind.STRUCTURE, name, "FFEW"))
        self.assertFalse(parsed.warnings)

    def test_drones_and_structures(self):
        parsed = self.parse(
            "[FFEW] Logi Pilot A (Oneiros)",
            "[KS88] Acolyte II (Acolyte II)",
            "[FRT] AB - Some Citadel (Astrahus)",
            "[AIR] Bowhead",
            "Guristas Murderer",
        )
        drone, structure, *npcs = [e.src for e in parsed.events[1:]]
        self.assertEqual((drone.kind, drone.name, drone.corp), (ActorKind.DRONE, "Acolyte II", "KS88"))
        self.assertEqual((structure.kind, structure.name), (ActorKind.STRUCTURE, "AB - Some Citadel"))
        self.assertEqual((structure.ship, structure.corp), ("Astrahus", "FRT"))
        self.assertEqual({n.kind for n in npcs}, {ActorKind.NPC})
        self.assertEqual(dict(parsed.warnings), {})

    def test_a_drone_alone_shows_the_layout(self):
        """It has its type's name where a pilot has theirs."""
        labels = ("Acolyte II [Acolyte II] [KS88]", "Oneiros [Bob] [FFEW]")
        self.assertEqual(self.parse(*labels).events[1].src.name, "Bob")

    def test_a_label_in_another_layout_is_read_the_usual_way(self):
        labels = ("Oneiros [Logi Pilot A] [FFEW]", "Loki", "Scythe [Logi Pilot B]", "Loki <PS>[SLUP] Pilot C")
        actors = [e.src for e in self.parse(*labels).events]
        self.assertEqual((actors[0].name, actors[0].corp), ("Logi Pilot A", "FFEW"))
        self.assertEqual((actors[1].kind, actors[1].ship), (ActorKind.SHIP_ONLY, "Loki"))
        self.assertEqual((actors[2].name, actors[2].corp), ("Logi Pilot B", None))
        self.assertEqual((actors[3].name, actors[3].corp, actors[3].alliance), ("Pilot C", "SLUP", "PS"))

    def test_usual_layouts_need_no_evidence(self):
        """Short names, and names of ship types, make a usual label no less usual."""
        cases = {
            "Loki [Raven]": ("Raven", None, None, "Loki"),
            "Loki [FFEW] [Raven]": ("Raven", "FFEW", None, "Loki"),
            "Loki [WEFEW] [FFEW] [Bob]": ("Bob", "FFEW", "WEFEW", "Loki"),
            "Raven [FFEW] Loki": ("Loki", "FFEW", None, "Raven"),
            "Loki Bob (HIREV) [-ENIE] - “Oneiros [Bob] [FFEW]”": ("Bob", "HIREV", "-ENIE", "Loki"),
        }
        for label, expected in cases.items():
            for damage in ((), ("Zed[ABC](Loki)",), (f"{expected[0]}[{expected[1] or 'ABC'}](Loki)",)):
                with self.subTest(label=label, damage=damage):
                    self.assertEqual(self.read(label, damage=damage), [expected])
                    parsed = self.parse(label, damage=damage)
                    self.assertEqual((dict(parsed.warnings), parsed.label_template["layouts"]), ({}, {}))

    def test_a_pilot_who_changes_corp_is_no_reason_to_doubt_the_layout(self):
        labels = ("Loki [FFEW] Logi Pilot A", "Loki [SLUP] Logi Pilot A", "Raven [FFEW] Logi Pilot B")
        self.assertEqual([r[1] for r in self.read(*labels)], ["FFEW", "SLUP", "FFEW"])
        self.assertEqual(dict(self.parse(*labels).warnings), {})

    def test_without_evidence_the_usual_reading_stays(self):
        parsed = self.parse("Oneiros [Bob] [FFEW]", "Guardian [Joe] [SLUP]")
        self.assertEqual([(e.src.name, e.src.corp) for e in parsed.events], [("FFEW", "Bob"), ("SLUP", "Joe")])
        self.assertEqual(parsed.label_template["layouts"], {})

    def test_contradictory_labels_are_read_the_usual_way_with_a_warning(self):
        parsed = self.parse("Oneiros [Logi Pilot A] [FFEW]", "Loki [FFEW] [Logi Pilot B]")
        read = [(e.src.name, e.src.corp) for e in parsed.events]
        self.assertEqual(read, [("FFEW", "Logi Pilot A"), ("Logi Pilot B", "FFEW")])
        self.assertEqual(dict(parsed.warnings), {UNREADABLE_LABELS: 1})

    def test_two_layouts_that_fit_equally_well_are_not_guessed_between(self):
        """Crow and Corax are both ship types, and either could be the pilot."""
        parsed = self.parse("[FFEW] Crow (Corax)")
        self.assertEqual([e.src.kind for e in parsed.events], [ActorKind.UNKNOWN])
        self.assertEqual(dict(parsed.warnings), {UNREADABLE_LABELS: 1})

    def test_labels_that_name_no_pilot_give_a_warning(self):
        cases = {
            "tickers only": ("[WEFEW] [FFEW] Oneiros", "[WEFEW] [FFEW] Guardian"),
            "one ticker on many ships": ("Oneiros [FFEW]", "Guardian [FFEW]", "Loki [FFEW]"),
            "no ship type": ("[FFEW] Logi Pilot A", "[FFEW] Logi Pilot B"),
            "no brackets": ("Logi Pilot A Oneiros", "Logi Pilot B Guardian"),
        }
        for title, labels in cases.items():
            with self.subTest(title):
                self.assertEqual(dict(self.parse(*labels, *labels).warnings), {UNREADABLE_LABELS: 2 * len(labels)})
        # The one repped is a pilot by a damage line, and FFEW a corp.
        parsed = self.parse("Oneiros [FFEW]", damage=["Bad Guy[ABC](Loki)", "Fleet Mate[FFEW](Loki)"])
        self.assertEqual(dict(parsed.warnings), {UNREADABLE_LABELS: 1})

    def test_labels_that_never_name_a_player_give_no_warning(self):
        cases = {
            "ship types": ("Oneiros", "Guardian", "Loki"),
            "NPCs": ("Guristas Murderer", "Guri Malakim Tornado", "[AIR] Bowhead"),
            "unknown objects": ("Some Gas (Fullerite-C60)", "Somebody", "Loki [Logi Pilot A]", "Loki [Logi Pilot B]"),
            "nobody": ("", "-", " - "),
        }
        for title, labels in cases.items():
            with self.subTest(title):
                self.assertEqual(dict(self.parse(*labels).warnings), {})

    def test_the_warning_is_never_mistaken_for_a_line(self):
        for warning in (UNREADABLE_LABELS, NEW_SHIP):
            self.assertNotEqual(skeleton(warning), warning)

    def test_a_pilot_in_a_ship_newer_than_the_catalog(self):
        """The labels of known ships show who is the pilot, in any order."""
        for layout in self.LAYOUTS:
            if layout in ("{ship} ({pilot})", "[{ship}] {pilot}"):
                continue  # objects can be called that: "Some Gas (Fullerite-C60)", "[AIR] Bowhead"
            if layout in ("[{corp}] {pilot} {ship}", "{ship} - {pilot} - [{corp}]"):
                continue  # where does the ship type end?
            for name in ("Logi Pilot N", "Rix"):
                with self.subTest(layout=layout, name=name):
                    labels = [self.label(layout, *pilot) for pilot in self.PILOTS]
                    new = self.label(layout, name, "ABC", "PS", "Newship")
                    expected = (name, "ABC" if "{corp}" in layout else None, "PS" if "{alliance}" in layout else None)
                    self.assertEqual(self.read(*labels, new)[-1], (*expected, "Newship"))
                    self.assertEqual(dict(self.parse(*labels, new, "Somebody").warnings), {NEW_SHIP: 1})

    def test_a_new_ship_alone_in_a_usual_layout(self):
        cases = {
            "Newship [WEFEW] [FFEW] [Logi Pilot]": ("Logi Pilot", "FFEW", "WEFEW", "Newship"),
            "Newship [FFEW] [Logi Pilot]": ("Logi Pilot", "FFEW", None, "Newship"),
            "Newship <WEFEW>[FFEW] Logi Pilot": ("Logi Pilot", "FFEW", "WEFEW", "Newship"),
        }
        for label, expected in cases.items():
            with self.subTest(label):
                self.assertEqual(self.read(label), [expected])
                self.assertEqual(dict(self.parse(label).warnings), {NEW_SHIP: 1})

    def test_a_new_ship_named_like_an_old_one(self):
        """The Navy Issues came later than the plain hulls. "Fleet Issue" is not the pilot of an Oracle."""
        for layout in (
            "{ship} [{alliance}] [{corp}] [{pilot}]",
            "{ship} <{alliance}>[{corp}] {pilot}",
            "{ship} [{pilot}]",
        ):
            with self.subTest(layout):
                known = self.label(layout, "Logi Pilot A", "FFEW", "WEFEW", "Oracle")
                new = self.label(layout, "Logi Pilot B", "FFEW", "WEFEW", "Oracle Fleet Issue")
                read = [(name, ship) for name, _, _, ship in self.read(known, new)]
                self.assertEqual(read, [("Logi Pilot A", "Oracle"), ("Logi Pilot B", "Oracle Fleet Issue")])

    def test_a_damage_line_tells_a_new_ship_or_its_pilot(self):
        self.assertEqual(self.read("Newship [Logi Pilot]", damage=["Logi Pilot[FFEW](Loki)"])[0][0], "Logi Pilot")
        damage = ["Bad Guy[ABC](Newship)"]
        self.assertEqual(self.read("Newship [Logi Pilot]", damage=damage), [("Logi Pilot", None, None, "Newship")])
        read = self.read("Newship Logi Pilot (FFEW) [WEFEW]", damage=damage)
        self.assertEqual(read, [("Logi Pilot", "FFEW", "WEFEW", "Newship")])
        parsed = self.parse("Newship", damage=damage)
        self.assertEqual((parsed.events[1].src.kind, parsed.events[1].src.ship), (ActorKind.SHIP_ONLY, "Newship"))
        self.assertEqual(dict(parsed.warnings), {NEW_SHIP: 1})

    def test_who_is_in_a_new_ship_is_not_guessed(self):
        """One label with one bracket could be anything. The log still says what is missing."""
        parsed = self.parse("Loki", "Newship [Logi Pilot]")
        self.assertEqual(parsed.events[1].src.kind, ActorKind.UNKNOWN)
        self.assertFalse(is_pvp(parsed.events[1]))
        self.assertEqual(dict(parsed.warnings), {NEW_SHIP: 1})

    def test_a_new_ship_and_a_pilot_without_a_sign_between_them(self):
        for layout in ("{ship} {pilot} ({corp}) [{alliance}]", "[{corp}] {pilot} {ship}"):
            with self.subTest(layout):
                new = self.label(layout, "Logi Pilot N", "FFEW", "WEFEW", "Newship")
                parsed = self.parse(*[self.label(layout, *pilot) for pilot in self.PILOTS], new)
                self.assertEqual(parsed.events[-1].src.kind, ActorKind.UNKNOWN)
                both = "Newship Logi Pilot N" if layout.startswith("{ship}") else "Logi Pilot N Newship"
                self.assertEqual(dict(parsed.warnings), {UNKNOWN_TYPE.format(both): 1})

    def test_what_is_no_pilot_in_a_new_ship(self):
        for known, *others in (
            ("Loki [WEFEW] [FFEW] [Logi Pilot A]", "Newfort [WEFEW] [FFEW] [J1234 - Some Citadel]"),
            ("Loki [WEFEW] [FFEW] [Logi Pilot A]", "Corvette Wreck [WEFEW] [FFEW] [Wreck of: Ibis — Pilot B]"),
            ("Loki [WEFEW] [FFEW] [Logi Pilot A]", "Corvette Wreck [WEFEW] [FFEW] [Pilot B]"),
            ("Loki [Logi Pilot A]", "Some Gas (Fullerite-C60)", "[NEW] Hauler"),
            ("Loki (Logi Pilot A)", "Some Gas (Fullerite-C60)"),
            ("[Logi Pilot A] Loki", "[NEW] Hauler"),
        ):
            with self.subTest(others):
                parsed = self.parse(*[known.replace("Loki", ship) for ship in ("Loki", "Raven", "Drake")], *others)
                self.assertEqual({e.src.kind for e in parsed.events[3:]}, {ActorKind.UNKNOWN})
                self.assertEqual(dict(parsed.warnings), {})

    def test_labels_without_a_ship_type_name_no_new_ships(self):
        for layout in ("{pilot} [{corp}]", "{pilot} [WEFEW] [{corp}]", "{pilot}'s Boat [{corp}] [{pilot}]"):
            with self.subTest(layout):
                labels = [layout.format(pilot=pilot, corp="FFEW") for pilot in ("Logi Pilot A", "Logi Pilot B")]
                parsed = self.parse(*labels)
                self.assertEqual({e.src.kind for e in parsed.events}, {ActorKind.UNKNOWN})
                self.assertEqual(dict(parsed.warnings), {UNREADABLE_LABELS: 2})

    def test_a_drone_newer_than_the_catalog(self):
        parsed = self.parse("Loki [WEFEW] [FFEW] [Logi Pilot A]", "Newdrone II [BCAUS] [KS88] [Newdrone II]")
        drone = parsed.events[1].src
        self.assertEqual((drone.kind, drone.name, drone.corp), (ActorKind.DRONE, "Newdrone II", "KS88"))


class OverviewLayoutUploadTest(DjangoTestCase):
    """Overview labels from the upload to the fight page."""

    @classmethod
    def setUpTestData(cls):
        cls.user = make_user("uploader", [(91000001, "Pilot Listener")])

    def setUp(self):
        self.client.force_login(self.user)
        # Analyses are cached by the fight's number and version, which other tests use again.
        for clear in (cache.clear, analysis.clear_lru):
            clear()
            self.addCleanup(clear)

    def upload(self, layout, extra=()):
        """A brawl with Bad Guy while three pilots rep the listener and a fourth one tackles him."""
        rep = REP_IN.replace("shield boosted", "armor repaired")
        messages = list(extra)
        for i in range(12):
            label = layout.format(ship="Oneiros", pilot=f"Logi Pilot {'ABC'[i % 3]}", corp="FFEW")
            tackler = layout.format(ship="Sabre", pilot="Tackle Pilot", corp="ABC")
            messages += [
                DMG_OUT.format(n=300, label="Bad Guy[ABC](Loki)", weapon="425mm AutoCannon II", q="Hits"),
                rep.format(n=200 + i, label=label, module="Large Remote Armor Repairer II"),
                TACKLE.format(src=tackler, tgt="you!"),
            ]
        file = SimpleUploadedFile("20261025_195145_91000001.txt", log_text(*messages))
        with offline(), self.captureOnCommitCallbacks(execute=True):
            response = self.client.post(reverse("fightlog:api_upload"), {"file": file})
        self.assertEqual(response.status_code, 200)
        return CombatLog.objects.get()

    def check_everyone_is_there(self, layout):
        log = self.upload(layout)
        self.assertEqual((log.status, log.warnings), (CombatLog.Status.PARSED, {}))
        fight = Fight.objects.get()
        rows = analysis.analysis(fight, {log.pk}, None, 10, False)["pilots"]
        reps = {row["name"]: (row["corp"], sum(row["rep_out"].values()), row["tackle_out"]) for row in rows}
        expected = {f"Logi Pilot {x}": ("FFEW", sum(200 + i for i in range(n, 12, 3)), 0) for n, x in enumerate("ABC")}
        expected["Tackle Pilot"] = ("ABC", 0, 12)
        self.assertEqual({name: reps.get(name) for name in expected}, expected)
        ships = dict(Participant.objects.filter(fight=fight).values_list("name", "ships"))
        self.assertEqual(set(ships), {*expected, "Bad Guy", "Pilot Listener"})
        self.assertNotContains(self.client.get(reverse("fightlog:my_logs")), "overview ship label")
        self.assertNotContains(self.client.get(fight.get_absolute_url()), "overview ship label")

    def test_pilot_before_corp(self):
        self.check_everyone_is_there("{ship} [{pilot}] [{corp}]")

    def test_ship_type_after_the_pilot(self):
        self.check_everyone_is_there("[{corp}] {pilot} ({ship})")

    def test_corp_between_pilot_and_ship_type(self):
        self.check_everyone_is_there("{pilot} [{corp}] ({ship})")

    def test_a_reparse_finds_the_pilots_of_older_logs(self):
        with mock.patch.object(LabelTemplate, "settle", lambda template: None):  # as if it learned nothing
            log = self.upload("[{corp}] {pilot} ({ship})")
        CombatLog.objects.filter(pk=log.pk).update(parser_version=1)
        logi = Participant.objects.filter(name__startswith="Logi Pilot")
        self.assertEqual(logi.count(), 0)
        with offline():
            call_command("fightlog_reparse", "--sync", stdout=StringIO())
        self.assertEqual(logi.count(), 3)

    def test_the_uploader_sees_that_a_label_cannot_be_read(self):
        log = self.upload("[{corp}] {ship}")
        self.assertEqual(log.warnings, {UNREADABLE_LABELS: 24})
        page = self.client.get(reverse("fightlog:my_logs"))
        self.assertContains(page, escape(UNREADABLE_LABELS))
        self.assertContains(page, reverse("fightlog:help"))
        page = self.client.get(Fight.objects.get().get_absolute_url())
        self.assertContains(page, escape(UNREADABLE_LABELS))

    def test_reps_from_a_ship_newer_than_the_catalog(self):
        rep = REP_IN.format(n=240, label="Newship [WEFEW] [FFEW] [New Pilot]", module="Large Remote Shield Booster II")
        log = self.upload("{ship} [WEFEW] [{corp}] [{pilot}]", extra=[rep] * 12)
        rows = analysis.analysis(Fight.objects.get(), {log.pk}, None, 10, False)["pilots"]
        reps = {row["name"]: (row["corp"], row["ships"], row["rep_out"]["shield"]) for row in rows}
        self.assertEqual(reps["New Pilot"], ("FFEW", "Newship", 12 * 240))
        self.assertEqual(log.warnings, {NEW_SHIP: 12})

    def test_a_log_with_nothing_but_a_new_ship_is_a_fight(self):
        rep = REP_IN.format(n=240, label="Newship [WEFEW] [FFEW] [New Pilot]", module="Large Remote Shield Booster II")
        file = SimpleUploadedFile("20261025_195145_91000001.txt", log_text(*[rep] * 12))
        with offline(), self.captureOnCommitCallbacks(execute=True):
            self.client.post(reverse("fightlog:api_upload"), {"file": file})
        self.assertEqual(CombatLog.objects.get().status, CombatLog.Status.PARSED)
        self.assertEqual(set(Participant.objects.values_list("name", flat=True)), {"New Pilot", "Pilot Listener"})

    def test_shot_wrecks_and_containers_are_not_in_the_fight(self):
        loot = ("Loki Wreck[ABC](Minmatar Advanced Cruiser Wreck)", "Loot[XYZ](Enormous Freight Container)")
        shots = [DMG_OUT.format(n=805, label=label, weapon="425mm AutoCannon II", q="Hits") for label in loot]
        log = self.upload(
            "{ship} [{pilot}]", extra=[*shots, MISS_OUT.format(name="Loot", weapon="425mm AutoCannon II")]
        )
        fight = Fight.objects.get()
        names = set(fight.participants.values_list("name", flat=True))
        self.assertEqual(names, {"Pilot Listener", "Bad Guy", "Tackle Pilot", *(f"Logi Pilot {x}" for x in "ABC")})
        result = analysis.analysis(fight, {log.pk}, None, 10, False)
        self.assertEqual([(row["name"], row["damage"]) for row in result["targets"]], [("Bad Guy", 12 * 300)])
        dealt = {row["name"]: row["damage_out"] for row in result["pilots"]}
        self.assertEqual(dealt["Pilot Listener"], 12 * 300)

    def test_shooting_a_container_is_no_fight(self):
        hit = DMG_OUT.format(
            n=805, label="Loot[XYZ](Enormous Freight Container)", weapon="425mm AutoCannon II", q="Hits"
        )
        file = SimpleUploadedFile("20261025_195145_91000001.txt", log_text(*[hit] * 6))
        with offline(), self.captureOnCommitCallbacks(execute=True):
            self.client.post(reverse("fightlog:api_upload"), {"file": file})
        self.assertEqual((CombatLog.objects.get().status, Fight.objects.count()), (CombatLog.Status.NO_PVP, 0))

    def test_the_label_warning_is_kept_among_many_unknown_lines(self):
        unknown = [f"{'x' * i} and{' y' * j}" for i in range(1, 9) for j in range(1, 9)]
        rep = REP_IN.format(n=1, label="[FFEW] Guardian", module="Large Remote Armor Repairer II")
        log = self.upload("{ship} [{pilot}]", extra=[*unknown, *unknown, rep])
        self.assertEqual((len(log.warnings), log.warnings.get(UNREADABLE_LABELS)), (51, 1))


class SplitTest(TestCase):
    def test_split_last_dash(self):
        self.assertEqual(split_last_dash("Loki - Pithum Booster"), ("Loki", "Pithum Booster"))
        self.assertEqual(split_last_dash("Augoror [PS] [P] - - Module"), ("Augoror [PS] [P]", "Module"))
        self.assertEqual(split_last_dash("Astrahus [FRT] [AB - Some] - - ECM"), ("Astrahus [FRT] [AB - Some]", "ECM"))
        self.assertEqual(split_last_dash("- Module"), ("", "Module"))
        self.assertEqual(split_last_dash("NoModule"), ("NoModule", None))

    def test_split_damage_body(self):
        self.assertEqual(
            split_damage_body("A[B](Loki) - 425mm AutoCannon II", CATALOG.is_weapon_name),
            ("A[B](Loki)", "425mm AutoCannon II"),
        )
        self.assertEqual(split_damage_body("Centii Plague", CATALOG.is_weapon_name), ("Centii Plague", None))
        self.assertEqual(
            split_damage_body("Mobile Small Warp Disruptor II - 720mm Howitzer Artillery II", CATALOG.is_weapon_name),
            ("Mobile Small Warp Disruptor II", "720mm Howitzer Artillery II"),
        )
        self.assertEqual(split_damage_body("Odd - Thing", CATALOG.is_weapon_name), ("Odd", "Thing"))

    def test_split_tackle(self):
        self.assertEqual(split_tackle("you to Drake"), ("you", "Drake"))
        self.assertEqual(split_tackle("Nighthawk to you!"), ("Nighthawk", "you"))
        self.assertEqual(split_tackle("Crow to Cenotaph"), ("Crow", "Cenotaph"))
        self.assertEqual(
            split_tackle("Arazu [Pilot Golf] - to Exequror [FRT] [Fly to Win] -"),
            ("Arazu [Pilot Golf]", "Exequror [FRT] [Fly to Win]"),
        )
        self.assertEqual(split_tackle("Lonely"), ("Lonely", ""))


class LinesTest(TestCase):
    def match(self, text, color=None):
        return match_combat(text, color, CATALOG.is_weapon_name)

    def test_damage_with_repeated_segment_and_deflected(self):
        ev = self.match(
            "211 to DO6H-Q - Some Hive[B.CI](Keepstar) - 250mm Railgun II - Hits - 250mm Railgun II - Hits (211 deflected)"
        )
        self.assertEqual((ev.kind, ev.amount, ev.quality, ev.deflected), (Kind.DAMAGE, 211, Quality.HITS, 211))
        self.assertEqual(ev.tgt, "DO6H-Q - Some Hive[B.CI](Keepstar)")

    def test_reps_cap_nos_jams(self):
        self.assertEqual(self.match("-0 remote capacitor transmitted to Basilisk - Large Cap").kind, Kind.CAP)
        self.assertEqual(self.match("24 remote armor repaired to Damaged Vessel - Rep").kind, Kind.REP_ARMOR)
        self.assertEqual(self.match("5 remote hull repaired by Oneiros - Hull Rep").kind, Kind.REP_HULL)
        out = self.match("+8 GJ energy drained from Pilgrim - Small Nos")
        self.assertEqual((out.kind, out.src), (Kind.NOS, "you"))
        inc = self.match("-8 GJ energy drained to Curse - Heavy Nos")
        self.assertEqual(inc.tgt, "you")
        jam_in = self.match("You're jammed by Kitsune - Gravimetric ECM II")
        self.assertEqual((jam_in.kind, jam_in.src), (Kind.JAM, "Kitsune"))
        jam_out = self.match("Draugur [VAULT] [S-4U] [Pilotmike66] - jammed - Gloom Radar ECM")
        self.assertEqual(jam_out.tgt, "Draugur [VAULT] [S-4U] [Pilotmike66]")
        burst = self.match("Your target locks broken by Tempest - Burst Jammer II")
        self.assertTrue(burst.aoe_hint)
        self.assertTrue(self.match("Tempest target locks broken - Burst Jammer II").aoe_hint)

    def test_neut_direction_comes_from_colour(self):
        text = "180 GJ energy neutralized Vexor Navy Issue - Medium Energy Neutralizer II"
        self.assertEqual(self.match(text, "0xff7fffff").src, "you")
        self.assertEqual(self.match(text, "0xffe57f7f").tgt, "you")
        self.assertIsNone(self.match(text, "0xff000000"))

    def test_misses(self):
        self.assertEqual(
            self.match("Your group of 425mm AutoCannon II misses Pilot November completely - 425mm AutoCannon II").tgt,
            "Pilot November",
        )
        self.assertEqual(self.match("Your Hobgoblin I misses Centii Plague completely - Hobgoblin I").kind, Kind.MISS)
        drone = self.match("Valkyrie II belonging to Pilot Oscar misses you completely - Valkyrie II")
        self.assertEqual((drone.src, drone.owner), ("Valkyrie II", "Pilot Oscar"))
        self.assertIsNone(self.match("Centii Plague misses you completely").module)

    def test_unknown(self):
        self.assertIsNone(self.match("Something entirely different"))
        self.assertTrue(skeleton("12 strange Line [x] here"))


class ReaderTest(TestCase):
    def test_header_filename_and_decoding(self):
        self.assertEqual(read_header(HEADER), ("Pilot Listener", 1792957905))
        self.assertEqual(parse_filename("20261025_195145_2113328928.txt"), (1792957905, 2113328928))
        self.assertEqual(parse_filename("20261025_195145.txt"), (1792957905, None))
        self.assertEqual(parse_filename("fight.txt"), (None, None))
        parsed = parse_log(HEADER.encode("cp1252") + "[ 2026.10.25 20:19:30 ] (combat) é\n".encode("cp1252"))
        self.assertEqual(parsed.combat_lines, 1)

    def test_full_pipeline_on_synthetic_lines(self):
        data = log_text(
            DMG_OUT.format(n=351, label="Pilot Kilo I[IMBCN](Cenotaph)", weapon="425mm AutoCannon II", q="Grazes"),
            DMG_IN.format(
                n=29, label="Teamsesh[FFEW](Sleipnir)", weapon="Domination Medium Proton Smartbomb", q="Hits"
            ),
            DMG_IN.format(n=376, label="Orthrus", weapon="", q="Hits").replace(" -  - ", " - "),
            DMG_OUT.format(n=500, label="Orthrus", weapon="800mm Repeating Cannon II", q="Hits"),
            REP_IN.format(n=250, label="Loki", module="Pithum B-Type Medium Remote Shield Booster"),
            NEUT.format(color="0xff7fffff", n=180, label="Vexor Navy Issue", module="Medium Energy Neutralizer II"),
            TACKLE.format(src="Crow", tgt="<u><b>Cenotaph</b></u>"),
            TACKLE.format(src="Nighthawk", tgt="you!"),
            "garbage line we do not know",
        )
        parsed = parse_log(data, CATALOG)
        self.assertEqual(parsed.listener, "Pilot Listener")
        self.assertEqual(parsed.combat_lines, 9)
        self.assertEqual(parsed.matched_lines, 8)
        self.assertTrue(parsed.warnings)
        by_line = {e.line_no: e for e in parsed.events}
        first = parsed.events[0]
        self.assertEqual(
            (first.kind, first.src.kind, first.tgt.name, first.amount),
            (Kind.DAMAGE, ActorKind.LISTENER, "Pilot Kilo I", 351),
        )
        self.assertTrue(first.flags & Flag.CAN_MISS)
        smart = [e for e in parsed.events if e.module == "Domination Medium Proton Smartbomb"][0]
        self.assertTrue(smart.flags & Flag.AOE)
        orthrus = [e for e in parsed.events if e.tgt.name == "Orthrus" or e.src.name == "Orthrus"]
        self.assertTrue(all((e.tgt if e.tgt.name == "Orthrus" else e.src).kind == ActorKind.NPC for e in orthrus))
        rep = [e for e in parsed.events if e.kind == Kind.REP_SHIELD][0]
        self.assertEqual((rep.src.kind, rep.src.ship), (ActorKind.SHIP_ONLY, "Loki"))
        observed = [e for e in parsed.events if e.flags & Flag.OBSERVED]
        self.assertEqual(len(observed), 1)
        self.assertTrue(by_line)

    def test_bare_pilot_with_player_module_is_a_pilot(self):
        data = log_text(
            DMG_IN.format(n=263, label="Pilot Papa", weapon="Dark Blood Large EMP Smartbomb", q="Hits"),
            "Pilot Quebec misses you completely - 75mm Gatling Rail II",
        )
        parsed = parse_log(data, CATALOG)
        self.assertEqual(parsed.events[0].src.kind, ActorKind.PILOT)
        self.assertEqual(parsed.events[1].src.kind, ActorKind.PILOT)

    def test_a_bare_name_does_not_tell_the_hull(self):
        """A miss on a Loki that is podded later is no sighting of the pod."""
        gun = "425mm AutoCannon II"
        parsed = parse_log(
            log_text(
                MISS_OUT.format(name="Bad Guy", weapon=gun),
                TACKLE.format(src="you", tgt="Bad Guy"),
                DMG_OUT.format(n=300, label="Bad Guy[ABC](Loki)", weapon=gun, q="Hits"),
                DMG_OUT.format(n=300, label="Bad Guy[ABC](Capsule)", weapon=gun, q="Hits"),
            ),
            CATALOG,
        )
        read = [(e.tgt.kind, e.tgt.name, e.tgt.corp, e.tgt.ship) for e in parsed.events]
        ships = (None, None, "Loki", "Capsule")
        self.assertEqual(read, [(ActorKind.PILOT, "Bad Guy", "ABC", ship) for ship in ships])
        podded = parsed.events[3].t
        hulls = build_store(parsed.events, 1, parsed.listener).meta["hulls"]
        self.assertEqual(
            hulls, [["p:Bad Guy", "Capsule", podded, podded], ["p:Bad Guy", "Loki", podded - 1, podded - 1]]
        )

    def test_context_lines(self):
        data = log_text(
            ("None", "Jumping from Jita to Perimeter"),
            ("None", "Undocking from Nema X - Moon 6 - Hedion University to Nema solar system."),
            (
                "question",
                '<a href="showinfo:1379//2120273592">PaidProgramming</a> wants you to join their fleet, do you accept?',
            ),
            (
                "question",
                'Are you sure you want to join the fleet commanded by <a href="showinfo:1376//90000099">Pilot Romeo</a>?',
            ),
            ("notify", "Following Pilot Sierra in warp"),
            ("notify", "Regrouping to Pilot Sierra"),
            ("notify", "Teamsesh has been invited to your fleet as a squad member"),
            ("notify", "Disembarking from ship"),
            ("notify", "Starting clone jumping"),
            ("notify", "425mm AutoCannon II deactivates as Pilot Tängo begins to explode."),
            ("notify", "Local spatial phenomena may cause strange effects on your ship systems."),
            ("notify", "Your cloak deactivates due to proximity to a nearby Wormhole K162."),
            ("notify", "Ship stopping"),
            ("info", "Something else"),
        )
        kinds = [(c.kind, c.name or c.system, c.character_id) for c in parse_log(data, CATALOG).context]
        self.assertEqual(
            kinds,
            [
                (ContextKind.SYSTEM, "Perimeter", None),
                (ContextKind.SYSTEM, "Nema", None),
                (ContextKind.FLEET_INVITE, "PaidProgramming", 2120273592),
                (ContextKind.FLEET_JOIN, "Pilot Romeo", 90000099),
                (ContextKind.FLEET_WARP, "Pilot Sierra", None),
                (ContextKind.REGROUP, "Pilot Sierra", None),
                (ContextKind.FLEET_MEMBER, "Teamsesh", None),
                (ContextKind.RESHIP, None, None),
                (ContextKind.CLONE_JUMP, None, None),
                (ContextKind.KILL_NOTICE, "Pilot Tängo", None),
                (ContextKind.WSPACE_HINT, None, None),
                (ContextKind.WORMHOLE_HINT, None, None),
            ],
        )
        from fightlog.parser import ContextEvent

        c = ContextEvent(1, ContextKind.SYSTEM, system="Jita", line_no=3)
        self.assertEqual(ContextEvent.from_dict(c.to_dict()), c)

    def test_non_english_detection(self):
        lines = ["Schaden {} an X".format(i) for i in range(25)]
        self.assertFalse(parse_log(log_text(*lines), CATALOG).is_english)
        self.assertTrue(parse_log(log_text("short"), CATALOG).is_english)


class ShapesFixtureTest(TestCase):
    """One anonymized line for each of the 2,000+ combat line shapes in the corpus."""

    def test_every_shape_parses(self):
        data = gzip.decompress((FIXTURES / "lines" / "shapes.txt.gz").read_bytes())
        parsed = parse_log(data, CATALOG)
        self.assertGreater(parsed.combat_lines, 2000)
        self.assertEqual(parsed.matched_lines, parsed.combat_lines, dict(parsed.warnings))

    def test_no_label_is_hard_to_read(self):
        """These are all real, and all in the usual layouts."""
        for path in sorted(FIXTURES.rglob("*.txt.gz")):
            with self.subTest(path.name):
                parsed = parse_log(gzip.decompress(path.read_bytes()), CATALOG)
                self.assertEqual((dict(parsed.warnings), parsed.label_template["layouts"]), ({}, {}))

    def test_fixtures_hold_no_real_names(self):
        """tools/anonymize.py replaces every player name, all-digit ones included."""
        for path in sorted(FIXTURES.rglob("*.txt.gz")):
            parsed = parse_log(gzip.decompress(path.read_bytes()), CATALOG)
            for event in parsed.events:
                for actor in (event.src, event.tgt):
                    if actor.kind in (ActorKind.PILOT, ActorKind.UNKNOWN):
                        self.assertFalse(actor.name and actor.name.isdigit(), f"{path.name}: {actor.name}")
                    self.assertFalse(actor.owner and actor.owner.isdigit(), f"{path.name}: {actor.owner}")


class CatalogTest(TestCase):
    def test_lookups(self):
        self.assertGreater(CATALOG.type_count, 10000)
        self.assertTrue(CATALOG.is_player_hull("Loki"))
        self.assertTrue(CATALOG.is_npc_name("Emergent Warden"))
        self.assertTrue(CATALOG.is_aoe("Domination Medium Proton Smartbomb"))
        self.assertTrue(CATALOG.is_aoe("Burst Jammer II"))
        self.assertFalse(CATALOG.is_aoe("425mm AutoCannon II"))
        self.assertTrue(CATALOG.can_miss("425mm AutoCannon II"))
        self.assertTrue(CATALOG.can_miss("Warrior II"))
        self.assertFalse(CATALOG.can_miss("Scourge Rage Heavy Assault Missile"))
        self.assertTrue(CATALOG.is_structure("Ansiblex Jump Gate"))
        self.assertTrue(CATALOG.is_charge_group("Light Missile"))
        self.assertEqual(CATALOG.longest_type_prefix("Brutix Pilotecho98")[1], "Pilotecho98")
        self.assertEqual(CATALOG.longest_type_prefix("Nothing Here"), (None, "Nothing Here"))
        self.assertEqual(CATALOG.get(""), [])
        self.assertEqual(CATALOG.by_id(29990).name, "Loki")
        self.assertIsNone(CATALOG.by_id(None))
        system = CATALOG.system(31001176)
        self.assertTrue(system.is_wspace)
        self.assertEqual(CATALOG.system_by_name("jita").system_id, 30000142)
        self.assertIsNone(CATALOG.system_by_name(None))

    def test_old_names_of_renamed_types(self):
        for old, new in LEGACY_NAMES.items():
            with self.subTest(old):
                self.assertTrue(CATALOG.is_known(new), "renamed again: point the old name at the current one")
                self.assertEqual(CATALOG.get(old), CATALOG.get(new))

    def test_an_npc_that_was_renamed_stays_an_npc_in_old_logs(self):
        for weapon in ("Inferno Torpedo", "425mm AutoCannon II"):
            with self.subTest(weapon):
                log = parse_log(log_text(DMG_IN.format(n=52, label="SARO Nemesis", weapon=weapon, q="Hits")))
                self.assertEqual([e.src.kind for e in log.events], [ActorKind.NPC])
