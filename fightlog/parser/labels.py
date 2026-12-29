"""Actor labels in combat lines.

Damage lines always use ``Pilot[CORP](Ship)`` whatever the client's settings,
and miss lines have only the bare name. Every other line uses the listener's
*overview ship label*, whose fields, order and brackets are configurable per
EVE account. The usual layouts:

    Loki                                         ship type only
    Ikitursa [Pilot Alfa]                        ship [pilot]
    Augoror [PS] [SLUP] [Pilot Bravo Two]        ship [alliance] [corp] [pilot]
    Loki <SPORK>[SLAPD] PilotCharlie             stock: ship <alliance>[corp] pilot
    Brutix Pilotecho98 (HIREV) [-ENIE] - “x”     ship pilot (corp) [alliance] - “ship name”
    Astrahus [FRT] [AB - Some Citadel]           structure: the name sits in the pilot slot
    Acolyte II [BCAUS] [KS88] [Acolyte II] -     drone: its own name in the pilot slot

``LabelTemplate`` learns, per log, which bracket holds the corp ticker when a
layout is ambiguous, using pilots whose damage lines identify them exactly. It
also learns layouts with the fields in any other order, but only from labels
that make no sense in the usual ones:

    Oneiros [Pilot Alfa] [SLUP]                  ship [pilot] [corp]
    [PS] [SLUP] Pilot Alfa (Oneiros)             [alliance] [corp] pilot (ship)
"""

import re
from collections import Counter, defaultdict
from dataclasses import dataclass, field, replace
from functools import lru_cache
from itertools import product
from typing import NamedTuple

from fightlog.catalog import CAT_CHARGE, CAT_DRONE, CAT_ENTITY, CAT_FIGHTER, CAT_SHIP, STRUCTURE_CATEGORIES, Catalog

from .events import Actor, ActorKind

DAMAGE_LABEL_RE = re.compile(r"^(?P<name>.*)\[(?P<corp>[^\[\]]*)\]\((?P<ship>[^()]*)\)$")
SHIP_NAME_RE = re.compile(r"(?:(?P<dash>\s+-\s+)|(?<=[\])>])\s*)[“\"](?P<name>.*)[”\"]\s*$")
BRACKET_RE = re.compile(r"<[^<>]*>|\[[^\[\]]*\]|\([^()]*\)")
MAX_TICKER = 5
NOT_IN_A_NAME = re.compile(r"[^\w' .-]")
# What pilots leave behind keeps their corp ticker. The catalog has hardly any of these types.
LEFT_BEHIND = (" Wreck", " Container")

# The types a label can belong to; everything else in the catalog never gets one.
LABELLED_CATEGORIES = frozenset({CAT_SHIP, CAT_DRONE, CAT_FIGHTER}) | STRUCTURE_CATEGORIES
MAX_TYPE_WORDS = 8  # no such type has a longer name
# A label's fields. A stretch of bare text can hold the ship type and the pilot at once.
SHIP, PILOT, CORP, ALLIANCE = "ship", "pilot", "corp", "alliance"
SHIP_PILOT, PILOT_SHIP = "ship pilot", "pilot ship"
BARE = "b"  # stands for bare text where a bracketed piece has its opening bracket
# Usual layouts with a ticker, by shape. With fewer brackets, a label looks like the name of an object.
TICKER_SHAPES = frozenset({"b[[", "b[[[", "b<[b"})
LAST_RESORT = 10  # the oddness of a layout with a ticker outside brackets
# Enough of a log to learn its layout from, however many different labels it holds.
MAX_SAMPLES = 200
MAX_SHAPES = 12

# The key in ParsedLog.warnings that counts events with a label we could not read a pilot from. Every
# other key is the skeleton of a line, and those can't look like this: they have no capitalized words.
UNREADABLE_LABELS = (
    "Some reps, cap, neuts, jams or tackle can't be tied to a pilot, because the parser can't read "
    "this log's overview ship label."
)
# Counts events with a type in the overview label that is newer than the catalog. Not like a line either.
UNKNOWN_TYPE = "Not in the type catalog: {}"


def parse_damage_label(text: str, catalog: Catalog) -> Actor:
    """``Pilot[CORP](Ship)``; anything else is a bare name, classified later."""
    text = text.strip()
    match = DAMAGE_LABEL_RE.match(text)
    if not match:
        return Actor(ActorKind.UNKNOWN, name=text or None, raw=text)
    name = match.group("name").strip()
    corp = match.group("corp") or None
    ship = match.group("ship").strip()
    return Actor(_kind_for_type(ship, name, catalog), name=name or None, ship=ship, corp=corp, raw=text)


def could_be_a_pilot(name: str) -> bool:
    """False for names that only structures and wrecks have: "J1234 - Some Citadel", "Wreck of: Ibis — Somebody"."""
    return bool(name) and " - " not in name and not NOT_IN_A_NAME.search(name)


def _kind_for_type(ship: str, name: str | None, catalog: Catalog, *, labelled: bool = True) -> str:
    categories = catalog.categories(ship)
    if CAT_SHIP in categories:
        return ActorKind.PILOT
    if categories & {CAT_DRONE, CAT_FIGHTER}:
        return ActorKind.DRONE
    if CAT_CHARGE in categories:
        return ActorKind.CHARGE
    if categories & STRUCTURE_CATEGORIES:
        return ActorKind.STRUCTURE
    if CAT_ENTITY in categories and not labelled:
        return ActorKind.NPC
    if ship.endswith(LEFT_BEHIND):
        return ActorKind.UNKNOWN
    # Not in the catalog (a new or renamed type). A name equal to its type is a
    # drone-like object; anything else labelled is most likely a pilot in a new hull.
    if name and name == ship:
        return ActorKind.DRONE
    return ActorKind.PILOT


class Reading(NamedTuple):
    """What a label says."""

    ship: str | None = None
    pilot: str | None = None
    corp: str | None = None
    alliance: str | None = None


class Piece(NamedTuple):
    """One bracket of a label, or one stretch of bare text between them."""

    opening: str
    text: str
    # Where the text names a type: SHIP, SHIP_PILOT or PILOT_SHIP → (ship type, pilot)
    types: dict[str, tuple[str, str | None]]


def _is_labelled_type(name: str, catalog: Catalog) -> bool:
    return any(info.name == name and info.category_id in LABELLED_CATEGORIES for info in catalog.get(name))


def _piece(opening: str, text: str, catalog: Catalog) -> Piece:
    types: dict[str, tuple[str, str | None]] = {}
    if _is_labelled_type(text.strip(), catalog):
        types[SHIP] = (text.strip(), None)
    if opening == BARE:
        info, rest = catalog.longest_type_prefix(text)
        if info and _undash(rest) and _is_labelled_type(info.name, catalog):
            types[SHIP_PILOT] = (info.name, _undash(rest))
        words = text.split(" ")
        for k in range(max(1, len(words) - MAX_TYPE_WORDS), len(words)):
            ship, pilot = " ".join(words[k:]), _undash(" ".join(words[:k]))
            if pilot and _is_labelled_type(ship, catalog):
                types[PILOT_SHIP] = (ship, pilot)
                break
    return Piece(opening, text, types)


def _undash(text: str) -> str:
    """Drop the dashes some players put between fields; names keep the ones inside."""
    text = text.strip()
    while text.startswith("- "):
        text = text[2:].lstrip()
    while text.endswith(" -"):
        text = text[:-2].rstrip()
    return "" if text == "-" else text


@dataclass
class LabelTokens:
    raw: str
    ship: str | None = None
    first_rest: str | None = None  # text after the ship type in the first bare segment
    brackets: list[tuple[str, str]] = field(default_factory=list)  # (opening char, content)
    trailing: str | None = None  # bare text after the brackets (stock layout pilot)
    ship_name: str | None = None
    pieces: tuple[Piece, ...] = ()  # the whole label in order, without the ship's own name
    is_structure: bool = False  # these can have any name, pilots can't

    @property
    def layout_shape(self) -> str:
        """The order of brackets and bare text, whatever they hold."""
        return "".join(p.opening for p in self.pieces)

    @property
    def types(self) -> set[str]:
        return {ship for p in self.pieces for ship, _ in p.types.values()}

    @property
    def names(self) -> set[str]:
        """Everything in the label that could be the pilot."""
        return {p.text for p in self.pieces} | {pilot for p in self.pieces for _, pilot in p.types.values() if pilot}

    @property
    def shape(self) -> str:
        parts = ["S" if self.ship else "?"]
        if self.first_rest:
            parts.append("b")
        parts.extend(o for o, _ in self.brackets)
        if self.trailing:
            parts.append("b")
        if self.ship_name:
            parts.append("q")
        return "".join(parts)


def tokenize_overview(text: str, catalog: Catalog) -> LabelTokens:
    text = text.strip()
    tokens = LabelTokens(raw=text)
    match = SHIP_NAME_RE.search(text)
    first_type, _ = catalog.longest_type_prefix(text)
    is_structure = first_type is not None and first_type.category_id in STRUCTURE_CATEGORIES
    if match and (match["dash"] or not is_structure):  # a structure's own name can be all in quotes
        tokens.ship_name = match.group("name")
        text = text[: match.start()]
    text = re.sub(r"(?:\s+-)+\s*$", "", text).strip()
    if text == "-":
        text = ""
    pieces: list[tuple[str, str]] = []
    pos = 0
    for m in BRACKET_RE.finditer(text):
        bare = _undash(text[pos : m.start()])
        if bare:
            pieces.append(("bare", bare))
        token = m.group(0)
        pieces.append((token[0], token[1:-1]))
        pos = m.end()
    tail = _undash(text[pos:])
    if tail:
        pieces.append(("bare", tail))
    if not pieces:
        return tokens
    if not catalog.is_npc_name(text):  # "[AIR] Bowhead" is an NPC's name, not a label
        tokens.pieces = tuple(
            _piece(BARE if kind == "bare" else kind, value, catalog) for kind, value in pieces if value.strip()
        )
        tokens.is_structure = any(catalog.has_category(name, *STRUCTURE_CATEGORIES) for name in tokens.types)
    if pieces[0][0] == "bare":
        ship_info, rest = catalog.longest_type_prefix(pieces[0][1])
        if ship_info:
            tokens.ship = ship_info.name
            tokens.first_rest = _undash(rest) or None
        else:
            tokens.first_rest = pieces[0][1]
        pieces = pieces[1:]
    trailing = []
    for kind, value in pieces:
        if kind == "bare":
            trailing.append(value)
        else:
            tokens.brackets.append((kind, value))
    tokens.trailing = " ".join(trailing) or None
    return tokens


@lru_cache(maxsize=None)
def _layouts(shape: str) -> tuple[tuple[str, ...], ...]:
    """Every way to hand out the fields over the pieces of a label.

    The ship type has to be there, because only the catalog tells a pilot's label from the name of an
    NPC or an object. The pilot may be missing: some players show nothing but tickers.
    """
    if len(shape) > 4:
        return ()
    bracketed = (SHIP, PILOT, CORP, ALLIANCE)
    found = []
    for roles in product(*(bracketed + (SHIP_PILOT, PILOT_SHIP) if o == BARE else bracketed for o in shape)):
        fields = " ".join(roles).split(" ")
        if SHIP in fields and len(set(fields)) == len(fields):
            found.append(roles)
    return tuple(found)


def _variants(shape: str, roles: tuple[str, ...]) -> dict[str, tuple[str, ...]]:
    """What a layout looks like on every label of its log: shape → roles. Empty fields drop out with
    their brackets, and a pilot always has a corp but not always an alliance."""
    variants: dict[str, tuple[str, ...]] = {}
    for missing in ((), (ALLIANCE,), (ALLIANCE, CORP)):
        kept = [(o, role) for o, role in zip(shape, roles) if role not in missing]
        variants.setdefault("".join(o for o, _ in kept), tuple(role for _, role in kept))
    return variants


def _oddness(shape: str, roles: tuple[str, ...]) -> int:
    """Picks between layouts that fit a log equally well. Usual is an alliance in angle brackets,
    failing that the corp next to the pilot, and tickers in brackets."""
    odd = 0
    for opening, role in zip(shape, roles):
        if role in (CORP, ALLIANCE):
            odd += LAST_RESORT if opening == BARE else (opening == "<") != (role == ALLIANCE)
    if CORP in roles and ALLIANCE in roles:
        # Without a pilot: the alliance comes first.
        pilot = next((i for i, role in enumerate(roles) if PILOT in role), len(roles))
        odd += abs(roles.index(ALLIANCE) - pilot) < abs(roles.index(CORP) - pilot)
    return odd


def _read(tokens: LabelTokens, roles: tuple[str, ...]) -> Reading | None:
    """Read a label in one layout; None if it can't be in that layout."""
    found: dict[str, str | None] = {}
    for piece, role in zip(tokens.pieces, roles):
        if role in (CORP, ALLIANCE):
            if len(piece.text) > MAX_TICKER:
                return None
            found[role] = piece.text
        elif role == PILOT:
            found[PILOT] = piece.text.strip()
        elif role in piece.types:
            found[SHIP], pilot = piece.types[role]
            if pilot:
                found[PILOT] = pilot
        else:
            return None
    if not tokens.is_structure and NOT_IN_A_NAME.search(found.get(PILOT) or ""):
        return None  # a ticker or a ship's own name between other signs, next to the pilot's name
    return Reading(**found)


class _Fit(NamedTuple):
    """How a layout does on a log, compared with the usual reading."""

    better: int  # the doubts it removes
    known: int  # labels it reads a known pilot from, and not in the wrong corp
    odd: int
    roles: dict[str, tuple[str, ...]]  # for the shapes it can be used for


@dataclass
class LabelTemplate:
    """What a log's overview label layout means, learned from known pilots and from the labels themselves."""

    one_ticker: str = "corp"  # role of a single [x] before a bracketed pilot
    two_tickers: tuple[str, str] = ("alliance", "corp")
    votes: Counter = field(default_factory=Counter)
    layouts: dict[str, tuple[str, ...]] = field(default_factory=dict)  # layout shape → role of each piece
    undecided: set[str] = field(default_factory=set)  # layout shapes that don't tell who the pilot is
    known_corps: dict[str, str] = field(default_factory=dict)  # pilot → corp, from damage lines
    known_tickers: set[str] = field(default_factory=set)
    samples: dict[str, list[LabelTokens]] = field(default_factory=dict)  # labels with brackets, per layout shape
    label_count: int = 0
    typed_count: int = 0  # labels with a ship type somewhere
    bare_pilots: int = 0  # labels that are nothing but the name of a pilot we know
    ship_last: set[str] = field(default_factory=set)  # what comes before a ship type, in labels without brackets
    typeless: set[str] = field(default_factory=set)  # what labels with brackets start with, if no type is in them

    def to_dict(self) -> dict:
        return {
            "one_ticker": self.one_ticker,
            "two_tickers": list(self.two_tickers),
            "votes": dict(self.votes),
            "layouts": {shape: list(roles) for shape, roles in self.layouts.items()},
        }

    def learn(self, tokens: LabelTokens, known_corps: dict[str, str]) -> None:
        """Take in one of the log's labels. ``known_corps``: the pilots we already know from damage lines."""
        self.known_corps = known_corps
        self.label_count += bool(tokens.pieces)
        self.typed_count += bool(tokens.types)
        if tokens.layout_shape == BARE:
            self.bare_pilots += tokens.pieces[0].text in known_corps
            if tokens.ship is None and PILOT_SHIP in tokens.pieces[0].types:
                self.ship_last.add(tokens.pieces[0].types[PILOT_SHIP][1])
        elif tokens.pieces:
            if not tokens.types:
                self.typeless.add(tokens.pieces[0].text)
            samples = self.samples.setdefault(tokens.layout_shape, [])
            if len(samples) < MAX_SAMPLES:
                samples.append(tokens)
        squares = [v for o, v in tokens.brackets if o == "["]
        if len(squares) < 2:
            return
        pilot, tickers = squares[-1], squares[:-1]
        corp = known_corps.get(pilot)
        if not corp:
            return
        if len(tickers) == 1:
            self.votes["one:" + ("corp" if tickers[0] == corp else "alliance")] += 1
        elif len(tickers) == 2:
            if tickers[1] == corp:
                self.votes["two:alliance,corp"] += 1
            elif tickers[0] == corp:
                self.votes["two:corp,alliance"] += 1

    def settle(self) -> None:
        if self.votes["one:alliance"] > self.votes["one:corp"]:
            self.one_ticker = "alliance"
        if self.votes["two:corp,alliance"] > self.votes["two:alliance,corp"]:
            self.two_tickers = ("corp", "alliance")
        self.known_tickers = set(self.known_corps.values())
        self._learn_layouts()
        self._spot_ticker_pilots()

    def read(self, tokens: LabelTokens) -> Reading:
        """What a label says in this log's layout, or in the usual one if it doesn't fit that."""
        roles = self.layouts.get(tokens.layout_shape)
        return (roles and _read(tokens, roles)) or self._read_usual(tokens)

    def read_new_type(self, tokens: LabelTokens) -> tuple[Reading, bool] | None:
        """Read a label as that of a pilot in a ship the catalog doesn't know yet: (what it says, whether that is sure).

        NPCs and objects can be newer than the catalog too, and a layout without the ship type can look the same. So
        something else has to show that there is a pilot, and where: a damage line, or the labels of known ships.
        """
        shape = tokens.layout_shape
        if len(shape) < 2 or tokens.is_structure:
            return None
        if self._joins_ship_and_pilot(shape):
            # There is no telling where a new type ends.
            *tickers, both = sorted((piece.text.strip() for piece in tokens.pieces), key=len)
            is_new = not tokens.types and all(len(ticker) <= MAX_TICKER for ticker in tickers)
            return (Reading(both), False) if is_new else None
        roles = self.layouts.get(shape, (SHIP,) if shape[0] == BARE else ())
        if SHIP not in roles:
            return None
        place = roles.index(SHIP)
        piece = tokens.pieces[place]
        ship = piece.text.strip()
        pieces = (*tokens.pieces[:place], piece._replace(types={SHIP: (ship, None)}), *tokens.pieces[place + 1 :])
        label = replace(tokens, ship=None if place else ship, first_rest=None, pieces=pieces)
        reading = self.read(label)
        pilot = reading.pilot or ""
        if reading.ship != ship or len(pieces) != sum(1 for text in reading if text):
            return None  # there is more in it than the fields of a pilot's label
        if ship in self.known_corps or ship in self.known_tickers or NOT_IN_A_NAME.search(ship):
            return None
        if self._is_misread(label, reading):
            return None
        if pilot in self.known_corps:
            return reading, True
        if not could_be_a_pilot(pilot) or shape in self.undecided or (len(shape) == 2 and shape != "b["):
            return None  # one such bracket can be part of a name: "Some Gas (Fullerite-C60)", "[AIR] Bowhead"
        if self._shows_pilots(shape):
            return reading, True
        # What starts with a type we know may well be the ship type and the pilot, and a short name a ticker.
        if tokens.types or min(len(ship), len(pilot)) <= MAX_TICKER:
            return None
        if self.typed_count * 2 < self.label_count and len(self.typeless) > 1:
            return None  # a layout without the ship type
        return reading, shape in TICKER_SHAPES

    def _joins_ship_and_pilot(self, shape: str) -> bool:
        """Whether this shape has the ship type and the pilot in one stretch of bare text."""
        if shape in self.layouts:
            return SHIP not in self.layouts[shape]
        named = [(tokens, self.read(tokens).pilot) for tokens in self.samples.get(shape, ()) if tokens.ship]
        named = [(tokens, pilot) for tokens, pilot in named if pilot]
        return bool(named) and all(pilot == tokens.first_rest for tokens, pilot in named)

    def _shows_pilots(self, shape: str) -> bool:
        """Whether the labels of ships we know leave no doubt where this shape has the pilot."""
        for tokens in self.samples.get(shape, ()):
            reading = self.read(tokens)
            pilot = reading.pilot
            if not pilot or pilot == reading.ship or tokens.is_structure or self._is_misread(tokens, reading):
                continue
            if tokens.ship and pilot == tokens.first_rest:
                continue  # behind the ship type, or part of a type like "Oracle Navy Issue"
            if pilot in self.known_corps or (len(pilot) > MAX_TICKER and could_be_a_pilot(pilot)):
                return True
        return False

    def is_unreadable(self, tokens: LabelTokens, actor: Actor) -> bool:
        """Whether a label belongs to a player and ``actor``, made from it, doesn't say which one."""
        if actor.kind == ActorKind.PILOT and actor.name not in self.known_corps and NOT_IN_A_NAME.search(actor.name):
            return True
        shipless = self.typed_count * 2 < self.label_count  # a layout without the ship type
        if tokens.layout_shape == BARE:
            if actor.kind == ActorKind.UNKNOWN and shipless and self.bare_pilots:
                return True
            _, pilot = tokens.pieces[0].types.get(PILOT_SHIP, (None, None))
            if pilot in self.known_corps:
                return actor.name not in self.known_corps
            # "Pilot Alfa Oneiros" could also be an NPC newer than the catalog, like "Guri Malakim Tornado",
            # so it takes two such names, and most of the log's labels.
            most = len(self.ship_last) > 1 and len(self.ship_last) * 2 > self.label_count
            return most and actor.kind == ActorKind.UNKNOWN and pilot in self.ship_last
        if not tokens.types:
            # Otherwise it is an object with brackets in its name, or a type the catalog doesn't know yet.
            return shipless and any(p.opening != BARE and len(p.text) <= MAX_TICKER for p in tokens.pieces)
        if actor.kind == ActorKind.SHIP_ONLY and (actor.corp or actor.alliance):
            return True
        reading = self.read(tokens)
        if reading.ship and reading.pilot in self.known_corps:
            return False
        if actor.kind in ActorKind.NON_SHIP and reading.pilot in (None, reading.ship):
            return False  # a drone or structure that nobody gave a name
        return tokens.layout_shape in self.undecided or self._is_misread(tokens, reading)

    def _read_usual(self, tokens: LabelTokens) -> Reading:
        corp = alliance = pilot = None
        angles = [v for o, v in tokens.brackets if o == "<"]
        rounds = [v for o, v in tokens.brackets if o == "(" and len(v) <= MAX_TICKER]
        squares = [v for o, v in tokens.brackets if o == "["]
        if angles:
            alliance = angles[0]
        if rounds:
            corp = rounds[0]
        bare_pilot = tokens.first_rest if tokens.ship else None
        bare_pilot = bare_pilot or tokens.trailing
        if bare_pilot:
            pilot = bare_pilot
            for value in squares:
                if corp is None:
                    corp = value
                elif alliance is None:
                    alliance = value
        elif squares:
            pilot = squares[-1]
            tickers = squares[:-1]
            if len(tickers) == 1:
                if self.one_ticker == "corp" and corp is None:
                    corp = tickers[0]
                elif alliance is None:
                    alliance = tickers[0]
            elif len(tickers) >= 2:
                first_role, second_role = self.two_tickers
                values = {first_role: tickers[-2], second_role: tickers[-1]}
                corp = corp or values["corp"]
                alliance = alliance or values["alliance"]
        return Reading(tokens.ship, pilot, corp, alliance)

    def _is_misread(self, tokens: LabelTokens, reading: Reading) -> bool:
        """Whether something in a reading can't be what it is taken for."""
        ship, pilot, corp, alliance = reading
        if ship not in tokens.types or len(corp or "") > MAX_TICKER or len(alliance or "") > MAX_TICKER:
            return True
        if pilot in self.known_corps:
            return False
        if pilot in self.known_tickers or not (tokens.names - {ship}).isdisjoint(self.known_corps):
            return True
        if pilot and len(pilot) > MAX_TICKER:
            return False
        # Passed over the only text that is too long for a ticker.
        return any(p.opening != BARE and len(p.text) > MAX_TICKER and p.text != ship for p in tokens.pieces)

    def _doubts(self, labels: list[LabelTokens], readings: list[Reading | None]) -> int:
        """How much speaks against these readings of one shape's labels."""
        doubts = 0
        wrong_corp = set()
        members = defaultdict(set)
        for tokens, reading in zip(labels, readings):
            if reading is None or self._is_misread(tokens, reading):
                doubts += 1
            if reading is None:
                continue
            ship, pilot, corp, alliance = reading
            known_corp = self.known_corps.get(pilot)
            if known_corp and (corp != known_corp if corp else alliance == known_corp):
                wrong_corp.add(pilot)  # once, however many ships: he may have changed corp since
            if pilot and pilot != ship:
                members[PILOT, pilot, CORP].add(corp)
                members[PILOT, pilot, ALLIANCE].add(alliance)
            if corp:
                members[CORP, corp, ALLIANCE].add(alliance)
        # A pilot is in one corp at a time, and both are in one alliance.
        contradictions = sum(len(several - {None}) - 1 for several in members.values() if several != {None})
        return doubts + len(wrong_corp) + contradictions

    def _known_pilots(self, readings: list[Reading | None]) -> int:
        known = self.known_corps
        return sum(1 for r in readings if r and r.pilot in known and r.corp in (None, known[r.pilot]))

    def _spot_ticker_pilots(self) -> None:
        """Notice "Oneiros [SLUP]", a ship type and a ticker, which looks just like a ship type and a pilot.

        It shows when all names in the log are in brackets, none is too long for a ticker, and one of them
        flies three ships. That is a good reason to warn, but no proof, so the labels are still read as usual.
        """
        ships = defaultdict(set)
        for tokens in (t for labels in self.samples.values() for t in labels):
            ship, pilot, _, _ = self.read(tokens)
            if not pilot or pilot == ship:
                continue
            in_brackets = any(p.opening != BARE and p.text.strip() == pilot for p in tokens.pieces)
            if len(pilot) > MAX_TICKER or pilot in self.known_corps or not in_brackets:
                return
            ships[pilot].add(ship)
        if any(len(flown) > 2 for flown in ships.values()):
            self.undecided.update(self.samples)

    def _learn_layouts(self) -> None:
        """Find the layouts of labels that the usual reading gets wrong.

        All labels of a log share one layout, unless the player switched profiles. So every layout is
        tried on all shapes it can take, and the one that removes the most doubts wins. If two of them
        do equally well and name different pilots, there is no telling: the usual reading stays.
        """
        pool = dict(sorted(self.samples.items(), key=lambda item: -len(item[1]))[:MAX_SHAPES])
        usual = {shape: self._doubts(labels, [self._read_usual(t) for t in labels]) for shape, labels in pool.items()}
        if not any(usual.values()):
            return
        readings: dict[tuple, list[Reading | None]] = {}
        doubts: dict[tuple, int] = {}
        for shape in pool:
            for roles in _layouts(shape):
                for key in _variants(shape, roles).items():
                    if key[0] in pool and key not in readings:
                        labels = pool[key[0]]
                        readings[key] = [_read(t, key[1]) for t in labels]
                        doubts[key] = self._doubts(labels, readings[key])

        def fit(shape: str, roles: tuple[str, ...]) -> _Fit:
            # A layout that makes no sense of most labels isn't this log's, even if it fits a pilot called Lone Wolf.
            gains = {
                k: usual[k[0]] - doubts[k]
                for k in _variants(shape, roles).items()
                if k[0] in pool and doubts[k] * 2 <= len(pool[k[0]])
            }
            return _Fit(
                sum(g for g in gains.values() if g > 0),
                sum(self._known_pilots(readings[k]) for k, g in gains.items() if g >= 0),
                _oddness(shape, roles),
                dict(k for k, g in gains.items() if g >= 0),
            )

        def same_pilots(shape: str, one: tuple[str, ...], other: tuple[str, ...]) -> bool:
            pairs = zip(readings[shape, one], readings[shape, other])
            return all(a is None or b is None or a[:2] == b[:2] for a, b in pairs)

        while True:
            fits = [f for shape in pool for roles in _layouts(shape) if (f := fit(shape, roles)).better]
            if not fits:
                return
            top = max(f[:2] for f in fits)
            tied = [f for f in fits if f[:2] == top]
            tied = [f for f in tied if f.odd < LAST_RESORT] or tied
            best = min(tied, key=lambda f: f.odd)
            for shape, roles in best.roles.items():
                if all(same_pilots(shape, roles, f.roles[shape]) for f in tied if shape in f.roles):
                    self.layouts[shape] = roles
                else:
                    self.undecided.add(shape)
                del pool[shape]


def _actor_in_new_type(tokens: LabelTokens, catalog: Catalog, template: LabelTemplate) -> Actor | None:
    """Who a label names if its ship type is newer than the catalog: UNKNOWN with that type when there is any doubt."""
    (ship, pilot, corp, alliance), is_sure = template.read_new_type(tokens) or (Reading(), False)
    if not ship or catalog.is_known(ship):
        return None
    kind = _kind_for_type(ship, pilot, catalog)
    if kind == ActorKind.UNKNOWN:
        return None
    if not is_sure:
        return Actor(ActorKind.UNKNOWN, name=tokens.first_rest or tokens.raw, ship=ship, raw=tokens.raw)
    return Actor(kind, name=pilot, ship=ship, corp=corp, alliance=alliance, raw=tokens.raw)


def parse_overview_label(tokens: LabelTokens, catalog: Catalog, template: LabelTemplate | None = None) -> Actor:
    template = template or LabelTemplate()
    raw = tokens.raw
    if not raw or raw == "-":
        return Actor(ActorKind.EMPTY, raw=raw)
    ship, pilot, corp, alliance = template.read(tokens)
    if ship is None or (tokens.first_rest and ship == tokens.ship):
        # The second is for types like "Oracle Navy Issue": before the catalog has it, "Navy Issue" looks like a pilot.
        actor = _actor_in_new_type(tokens, catalog, template)
        if actor:
            return actor
    if ship is None:
        # No ship type where we looked for it: an NPC, or a name we don't know.
        name = tokens.first_rest or raw
        if catalog.is_npc_name(name):
            return Actor(ActorKind.NPC, name=name, raw=raw)
        if catalog.is_player_hull(name):
            return Actor(ActorKind.SHIP_ONLY, ship=name, raw=raw)
        return Actor(ActorKind.UNKNOWN, name=name, raw=raw)
    categories = catalog.categories(ship)
    if pilot:
        if pilot == ship or catalog.has_category(pilot, CAT_DRONE, CAT_FIGHTER):
            kind = ActorKind.DRONE if categories & {CAT_DRONE, CAT_FIGHTER} else ActorKind.STRUCTURE
            return Actor(kind, name=pilot, ship=ship, corp=corp, alliance=alliance, raw=raw)
        if categories & STRUCTURE_CATEGORIES:
            return Actor(ActorKind.STRUCTURE, name=pilot, ship=ship, corp=corp, alliance=alliance, raw=raw)
        if categories & {CAT_DRONE, CAT_FIGHTER}:
            return Actor(ActorKind.DRONE, name=ship, ship=ship, corp=corp, alliance=alliance, owner=pilot, raw=raw)
        return Actor(ActorKind.PILOT, name=pilot, ship=ship, corp=corp, alliance=alliance, raw=raw)
    if CAT_SHIP in categories and catalog.is_player_hull(ship):
        return Actor(ActorKind.SHIP_ONLY, ship=ship, corp=corp, alliance=alliance, raw=raw)
    if categories & {CAT_DRONE, CAT_FIGHTER}:
        return Actor(ActorKind.DRONE, name=ship, ship=ship, corp=corp, alliance=alliance, raw=raw)
    if categories & STRUCTURE_CATEGORIES:
        return Actor(ActorKind.STRUCTURE, name=ship, ship=ship, corp=corp, alliance=alliance, raw=raw)
    if CAT_ENTITY in categories:
        return Actor(ActorKind.NPC, name=raw, raw=raw)
    return Actor(ActorKind.UNKNOWN, name=raw, ship=ship, raw=raw)
