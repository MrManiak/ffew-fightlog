"""Fight rebuild (technical plan §4.2 and §5): everything derived from a fight's logs."""

from collections import Counter, defaultdict
from datetime import datetime
from datetime import timezone as dt_timezone
from typing import NamedTuple

from django.db import transaction
from django.db.models import F
from django.utils import timezone

from allianceauth.authentication.models import CharacterOwnership
from allianceauth.services.hooks import get_extension_logger

from fightlog import app_settings
from fightlog.analysis.aggregate import Perspective, aggregate
from fightlog.analysis.attribution import ShipOnlyActor, attribute, parse_ship_only_key
from fightlog.analysis.dedupe import assign_dup_groups
from fightlog.analysis.engagements import name_misses
from fightlog.analysis.hulls import HullTimeline
from fightlog.analysis.identity import FRIENDLY_ACT, HOSTILE_ACT, display_name
from fightlog.analysis.offsets import estimate_offsets
from fightlog.analysis.sides import KillmailEvidence, collect_interactions, guess_sides, make_party, move_for
from fightlog.analysis.store import FIGHT_COLUMNS, EventStore
from fightlog.catalog import load_catalog
from fightlog.models import (
    AttributionOverride,
    CombatLog,
    Fight,
    FightData,
    FightDataChunk,
    FightKillmail,
    FriendlyEntity,
    Participant,
    ParticipantShip,
    Side,
    SideOverride,
)
from fightlog.parser import ActorKind, ContextEvent, ContextKind

from . import resolve, zkb
from .fights import is_kept_when_empty

logger = get_extension_logger(__name__)

PARTY_KINDS = (ActorKind.PILOT, ActorKind.STRUCTURE, ActorKind.DRONE)

# The only fight columns a rebuild writes. A rebuild works on a copy loaded when it started, so
# saving every column would undo a delete or restore made while it ran.
REBUILT_FIELDS = ["title", "system", "system_source", "start_at", "end_at", "summary", "built_version", "updated_at"]


def _dt(epoch: int) -> datetime:
    return datetime.fromtimestamp(epoch, tz=dt_timezone.utc)


def _merge_actor(into: dict, actor: dict) -> None:
    for key, value in actor.items():
        if key == "listener":
            into["listener"] = into.get("listener") or value
        elif value and not into.get(key):
            into[key] = value


def merge_engagements(engagements, offsets: dict[int, int] | None = None):
    """Engagement stores → one fight store (sorted, offsets applied) + actor info + hulls."""
    offsets = offsets or {}
    rows = []
    actor_info: dict[str, dict] = {}
    hull_obs = []
    stores = name_misses([EventStore.decode(engagement.store) for engagement in engagements])
    for engagement, store in zip(engagements, stores):
        actors, modules = store.actors, store.modules
        for actor in actors:
            _merge_actor(actor_info.setdefault(actor["key"], {"key": actor["key"]}), actor)
        shift = offsets.get(engagement.log_id, 0)
        for key, ship, first, last in store.meta.get("hulls", []):
            hull_obs.append((key, ship, first - shift, last - shift, engagement.log_id))
        log_id = engagement.log_id
        for t, kind, src, tgt, module, amount, quality, flags, line_no in store.rows():
            rows.append(
                (
                    t - shift,
                    kind,
                    actors[src]["key"],
                    actors[tgt]["key"],
                    modules[module] if module >= 0 else None,
                    amount,
                    quality,
                    flags,
                    line_no,
                    log_id,
                )
            )
    rows.sort(key=lambda r: (r[0], r[9], r[8]))
    fight_store = EventStore(FIGHT_COLUMNS)
    for t, kind, src, tgt, module, amount, quality, flags, line_no, log_id in rows:
        fight_store.append(
            t=t,
            kind=kind,
            src=fight_store.actor_id(actor_info[src]),
            tgt=fight_store.actor_id(actor_info[tgt]),
            module=fight_store.module_id(module),
            amount=amount,
            quality=quality,
            flags=flags,
            line_no=line_no,
            log_id=log_id,
            dup_group=-1,
        )
    return fight_store, actor_info, hull_obs


def fleet_periods(context: list[dict], session_start: int | None) -> list[tuple[int, int, set[str]]]:
    """(start, end, member names) per fleet the listener was in, from context lines."""
    events = sorted((ContextEvent.from_dict(c) for c in context), key=lambda c: c.t)
    periods: list[tuple[int, int, set[str]]] = []
    start = session_start or (events[0].t if events else 0)
    members: set[str] = set()
    for event in events:
        if event.kind in ContextKind.FLEET_START_KINDS:
            if members:
                periods.append((start, event.t, members))
            start, members = event.t, {event.name} if event.name else set()
        elif event.kind in ContextKind.FLEET_KINDS and event.name:
            members.add(event.name)
    if members:
        periods.append((start, 2**31 - 1, members))
    return periods


def system_from_logs(engagements) -> tuple[str | None, bool]:
    """(the system most logs were in, whether one of them may have been in w-space), technical plan §6.

    Each engagement goes by the last system line before it. What comes later says nothing about the fight:
    a pilot who was podded undocks at home while the others fight on.
    """
    votes: dict[tuple[int, str], None] = {}  # (log, system), once each and in order
    for engagement in engagements:
        start, end = int(engagement.start_at.timestamp()), int(engagement.end_at.timestamp())
        system, hint_since_system = None, False
        for c in sorted(engagement.log.context or [], key=lambda c: c["t"]):
            if c["t"] > end:
                break
            if c["kind"] == ContextKind.SYSTEM and c["t"] <= start:
                system, hint_since_system = c.get("system"), False
            elif c["kind"] in (ContextKind.WSPACE_HINT, ContextKind.WORMHOLE_HINT):
                # Wormhole jumps are never logged: after a hint, the last system line may be stale.
                if system or c["t"] >= start - 3600:
                    hint_since_system = True
        if hint_since_system:
            return None, True
        if system:
            votes[engagement.log_id, system] = None
    names = Counter(system for _, system in votes)
    return (names.most_common(1)[0][0] if names else None), False


def identify(
    actor_info: dict, resolved: dict, km_affiliation: dict, corps: dict, alliances: dict, at: datetime
) -> dict[str, dict]:
    """Who each actor flew for (plan §5.2), so that everyone with the same corporation ticker ends up together.

    A ticker in a log is from the time of the fight. ESI, and our cache of it, only know where a pilot was at some
    other time. So a ticker means the corporation it belongs to, never the one we have on file for a pilot seen with it.
    """
    corp_by_ticker = {corp.ticker: corp_id for corp_id, corp in sorted(corps.items())}
    alliance_by_ticker = {alliance.ticker: alliance_id for alliance_id, alliance in sorted(alliances.items())}
    # One alliance for all of a corporation: what this fight's killmails say, else ESI's answer closest to the fight.
    answers = [(corp.fetched_at, corp.id, corp.alliance_id) for corp in corps.values()]
    answers += [(rn.resolved_at, rn.corporation_id, rn.alliance_id) for rn in resolved.values()]
    answers.sort(key=lambda answer: abs(answer[0] - at), reverse=True)
    alliance_of = {corp_id: alliance_id for _, corp_id, alliance_id in answers}
    alliance_of.update({corp_id: alliance_id for _, corp_id, alliance_id in km_affiliation.values()})
    alliance_of[None] = None
    # Only overview labels can show an alliance ticker, and it holds for the pilots without such a label too.
    alliance_label = {i["corp"]: i["alliance"] for i in actor_info.values() if i.get("corp") and i.get("alliance")}

    identity: dict[str, dict] = {}
    for key, info in actor_info.items():
        if info.get("kind") not in PARTY_KINDS:
            continue
        ticker = info.get("corp")
        character_id = corp_id = alliance_id = None
        rn = resolved.get(info.get("name")) if key.startswith("p:") else None
        if rn and rn.character_id:
            character_id, corp_id = rn.character_id, rn.corporation_id
        if key in km_affiliation:
            character_id, corp_id, alliance_id = km_affiliation[key]
        elif ticker in corp_by_ticker:
            corp_id = corp_by_ticker[ticker]
        elif ticker in alliance_by_ticker:
            # An overview label with only the alliance's ticker reads like one with only the corporation's.
            alliance_id, ticker = alliance_by_ticker[ticker], None
            if alliance_of.get(corp_id) != alliance_id:
                corp_id = None
        elif ticker and corp_id in corps:
            corp_id = None  # that corporation has another ticker: the pilot has moved, before the fight or since
        if corp_id in corps:
            ticker = corps[corp_id].ticker
        alliance_ticker = alliance_label.get(ticker) or info.get("alliance")
        alliance_id = alliance_id or alliance_of.get(corp_id) or alliance_by_ticker.get(alliance_ticker)
        if alliance_id in alliances:
            alliance_ticker = alliances[alliance_id].ticker
        identity[key] = {
            "character_id": character_id,
            "corp_id": corp_id,
            "corp_ticker": (ticker or "")[:10],
            "alliance_id": alliance_id,
            "alliance_ticker": (alliance_ticker or "")[:10],
        }
    return identity


def friendly_groups() -> set[str]:
    """The groups (see ``Party``) of the allies configured by curators."""
    kinds = {FriendlyEntity.EntityType.ALLIANCE: "a", FriendlyEntity.EntityType.CORPORATION: "c"}
    return {f"{kinds[e.entity_type]}:{e.entity_id}" for e in FriendlyEntity.objects.all()}


class Identities(NamedTuple):
    by_key: dict[str, dict]  # participant key → what ``identify`` found
    killmail_links: list[FightKillmail]
    km_names: dict[int, str]  # character ID → name, of everyone on the killmails
    on_core_kills: set[str]  # participant keys
    owned_ids: set[int]  # the character IDs in ``by_key`` that are registered in Alliance Auth


class FightRebuilder:
    def __init__(self, fight: Fight):
        self.fight = fight
        self.catalog = load_catalog()
        self.apart: dict[str, int | None] = {}  # friendly pilots whose group is not → the side they fought on
        self.failed_lookups: list[str] = []  # what ESI didn't answer during this rebuild

    def run(self) -> Fight | None:
        with resolve.noting_failures() as self.failed_lookups:
            return self._run()

    def _run(self) -> Fight | None:
        fight = self.fight
        started_version = fight.data_version
        engagements = list(fight.engagements.select_related("log").order_by("start_at", "pk"))
        if not engagements:
            return self._empty(started_version)
        logs = {e.log_id: e.log for e in engagements}
        listener_keys = {log_id: f"p:{log.listener_name}" for log_id, log in logs.items()}
        # An excluded log only names pilots: it has no say in the numbers, the sides or how long the fight was. When
        # all of them are excluded, nobody is counted, and the fight keeps its sides and its time.
        active = set(logs) - set(fight.log_exclusions.values_list("log_id", flat=True))
        used_logs = {log_id: log for log_id, log in logs.items() if log_id in active} or logs
        uploaders = {listener_keys[log_id] for log_id in used_logs}

        # 1. Merge, estimate clock offsets, merge again with offsets applied.
        raw_store, _, _ = merge_engagements(engagements)
        offsets, offset_evidence = estimate_offsets(
            raw_store, listener_keys, app_settings.FIGHTLOG_CLOCK_OFFSET_SEARCH_SECONDS
        )
        store, actor_info, hull_obs = merge_engagements(engagements, offsets)
        for log_id, log in logs.items():
            if log.clock_offset != offsets.get(log_id, 0):
                CombatLog.objects.filter(pk=log_id).update(clock_offset=offsets.get(log_id, 0))
        times = store.column("t")
        used_rows = [i for i, log_id in enumerate(store.column("log_id")) if log_id in used_logs]
        start, end = times[used_rows[0]], times[used_rows[-1]]

        # 2. Identities.
        who = self._identities(actor_info, hull_obs, logs.values(), listener_keys, _dt(start))
        identity = who.by_key

        # 3. Hulls, then cross-log duplicates. Matching names ship-only actors event by event.
        hulls = HullTimeline()
        for key, ship, first, last, log_id in hull_obs:
            hulls.add(key, ship, first, last, "killmail" if log_id is None else "peer_log")
        attribution_overrides = {
            f"s:{o.log_id}:{o.polarity}:{o.raw_label}": o.participant_key
            for o in AttributionOverride.objects.filter(fight=fight)
            if o.participant_key in identity  # the chosen pilot may have left with a deleted or moved log
        }
        assign_dup_groups(
            store,
            listener_keys,
            hulls,
            app_settings.FIGHTLOG_DEDUPE_TOLERANCE_SECONDS,
            {label: actor_info[pilot_key] for label, pilot_key in attribution_overrides.items()},
        )

        # 4. Sides.
        allies = friendly_groups()
        parties = {
            key: make_party(
                key,
                ident["corp_id"],
                ident["corp_ticker"],
                ident["alliance_id"],
                ident["alliance_ticker"],
                allies,
                aa_owned=ident["character_id"] in who.owned_ids,
                has_log=key in uploaders,
            )
            for key, ident in identity.items()
        }
        evidence = store if len(used_rows) == len(store) else store.pick(used_rows)
        hostile, friendly, aoe = collect_interactions(evidence, set(parties))
        fleet_pairs = []
        for log in used_logs.values():
            session = int(log.session_started_at.timestamp()) if log.session_started_at else None
            for p_start, p_end, members in fleet_periods(log.context or [], session):
                if p_start <= end and p_end >= start:
                    for member in members:
                        if f"p:{member}" in parties:
                            fleet_pairs.append((listener_keys[log.pk], f"p:{member}"))
        killmail_evidence = []
        for link in who.killmail_links:
            if link.role != "core":
                continue
            km = link.killmail
            total = sum(a.get("damage_done", 0) for a in km.attackers) or 1
            attackers = []
            for a in km.attackers:
                name = who.km_names.get(a.get("character_id"))
                if name:
                    attackers.append((f"p:{name}", a.get("damage_done", 0) / total, bool(a.get("aoe_suspect"))))
            victim = who.km_names.get(km.victim_character_id)
            killmail_evidence.append(KillmailEvidence(f"p:{victim}" if victim else None, attackers))
        overrides = {o.participant_key: o for o in SideOverride.objects.filter(fight=fight).select_related("side")}
        pinned = {k: o.side.order if o.side else None for k, o in overrides.items()}
        shown = fight.participants.filter(side__isnull=False, side_source="auto").values_list("key", "side__order")
        result = guess_sides(
            parties,
            hostile,
            friendly,
            aoe,
            fleet_pairs,
            killmail_evidence,
            allies,
            pinned=pinned,
            min_confidence=app_settings.FIGHTLOG_SIDE_MIN_CONFIDENCE,
            shown=dict(shown),
            named=set(fight.sides.filter(name_is_manual=True).values_list("order", flat=True)),
        )
        for key, party in parties.items():
            covered_by = move_for(party, overrides)
            if covered_by:
                overrides[key] = overrides[covered_by]
        side_index: dict[str, int | None] = {}
        for key in parties:
            if key in overrides:
                side_index[key] = overrides[key].side.order if overrides[key].side else None
            else:
                side_index[key] = result.side_of(key)

        # 5. Ship-only actors: the events that matching could not name.
        actor_times: dict[str, list[int]] = defaultdict(list)
        src_col, tgt_col = store.column("src"), store.column("tgt")
        for i in range(len(store)):
            for idx in (src_col[i], tgt_col[i]):
                key = store.actors[idx]["key"]
                if key.startswith("s:"):
                    actor_times[key].append(times[i])
        for key in [k for k, info in actor_info.items() if info.get("kind") == ActorKind.SHIP_ONLY]:
            if key not in actor_times:
                del actor_info[key]
        ship_only = []
        for key, ts in actor_times.items():
            parsed = parse_ship_only_key(key)
            if parsed and parsed[0] in listener_keys:
                ship_only.append(
                    ShipOnlyActor(
                        key,
                        parsed[0],
                        parsed[1],
                        actor_info[key].get("ship") or parsed[2],
                        ts,
                        listener_keys[parsed[0]],
                        frozenset(filter(None, (actor_info[key].get("corp"), actor_info[key].get("alliance")))),
                    )
                )
        log_windows: dict[str, list[tuple[int, int]]] = defaultdict(list)  # what each session of a listener covers
        for log in sorted(logs.values(), key=lambda log: log.session_started_at or log.first_event_at, reverse=True):
            windows = log_windows[listener_keys[log.pk]]
            # The client writes until the upload, also when nothing more happens to the pilot. A session that another
            # one follows ended before the upload, and only its last event tells until when it surely ran.
            last = log.last_event_at if windows else max(log.last_event_at, log.created_at)
            span = (log.session_started_at or log.first_event_at, last)
            windows.append(tuple(int(when.timestamp()) - offsets.get(log.pk, 0) for when in span))
        pilots = {k for k, i in actor_info.items() if i.get("kind") == ActorKind.PILOT and k in parties}
        tickers = {k: {i["corp_ticker"], i["alliance_ticker"]} - {""} for k, i in identity.items()}
        # A registered pilot who flew for the enemy is friendly, but it was the enemy he helped, and us he shot.
        self.apart = {key: result.side_of_group.get(group) for key, group in result.apart.items()}
        fought_for = {**side_index, **self.apart}
        attributions = attribute(ship_only, fought_for, pilots, hulls, log_windows, attribution_overrides, tickers)
        for actor in ship_only:
            if actor.key in attributions:
                side_index[actor.key] = side_index.get(attributions[actor.key][0])
            elif actor.key in overrides:
                side_index[actor.key] = overrides[actor.key].side.order if overrides[actor.key].side else None
            else:
                listener_side = fought_for.get(actor.listener_key)
                if actor.polarity == FRIENDLY_ACT:
                    side_index[actor.key] = listener_side
                elif actor.polarity == HOSTILE_ACT and listener_side == 0:
                    side_index[actor.key] = 1
                else:
                    side_index[actor.key] = None

        known_before = fight.participants.exclude(character_id=None).count()
        with transaction.atomic():
            self._take_over_edits()
            sides = self._save_sides(side_index)
            self._save_participants(
                actor_info,
                identity,
                side_index,
                sides,
                result,
                overrides,
                attributions,
                hulls,
                listener_keys,
                who.owned_ids,
            )
            self._link_victims()
            self._save_system_and_title([e for e in engagements if e.log_id in used_logs], start, sides)
            self._save_store(store)
            fight.start_at, fight.end_at = _dt(start), _dt(end)
            counted = {actor["key"] for actor in evidence.actors} | who.on_core_kills if active else set()
            listeners = {listener_keys[log_id] for log_id in active}
            missing_since = (fight.summary or {}).get("lookups_missing_since")
            fight.summary = self._summary(store, active, counted, listeners, offsets, offset_evidence)
            if self.failed_lookups:  # tasks.retry_lookups has another go
                fight.summary["lookups_missing_since"] = missing_since or int(timezone.now().timestamp())
            elif missing_since or known_before < 2 <= fight.participants.exclude(character_id=None).count():
                # The kill checks so far went by the few pilots we knew, and with one nothing is found: make another.
                # The second case is for fights from before we noted what is missing.
                Fight.objects.filter(pk=fight.pk).update(zkb_coverage="")
            fight.built_version = started_version
            fight.save(update_fields=REBUILT_FIELDS)
        return fight

    def _identities(
        self, actor_info: dict[str, dict], hull_obs: list[tuple], logs, listener_keys: dict[int, str], at: datetime
    ) -> Identities:
        """Who everyone was at the time of the fight: labelled pilot names → ESI, killmail participants → names.

        Adds the pilots who are only on killmails to ``actor_info``, and the hulls on killmails to ``hull_obs``."""
        pilot_names = {
            info["name"]
            for key, info in actor_info.items()
            if key.startswith("p:") and info.get("name") and info.get("kind") in PARTY_KINDS
        }
        zkb.drop_stray_kills(self.fight)
        killmail_links = list(self.fight.fight_killmails.select_related("killmail"))
        km_char_ids = set()
        for link in killmail_links:
            km = link.killmail
            km_char_ids.add(km.victim_character_id)
            km_char_ids.update(a.get("character_id") for a in km.attackers)
        km_names = resolve.resolve_character_ids(km_char_ids) if km_char_ids else {}
        # No log shows the corporation of these, the uploaders above all. One who joined since we last asked
        # would bring his former alliance to our side.
        unlabelled = {info.get("name") for info in actor_info.values() if not info.get("corp")}
        resolve.resolve_names(pilot_names & unlabelled, since=at)

        # Killmail affiliations are historical: they win for pilots on this fight's killmails.
        km_affiliation: dict[str, tuple] = {}
        on_core_kills: set[str] = set()
        for link in killmail_links:
            km = link.killmail
            entries = [
                (km.victim_character_id, km.victim_corporation_id, km.victim_alliance_id, km.victim_ship_type_id, True)
            ]
            entries += [
                (a.get("character_id"), a.get("corporation_id"), a.get("alliance_id"), a.get("ship_type_id"), False)
                for a in km.attackers
            ]
            is_core = link.role == "core"
            for cid, corp_id, alliance_id, ship_id, _ in entries:
                key = f"p:{km_names.get(cid)}"
                if cid not in km_names or not (is_core or key in actor_info):
                    continue  # who is on related kills only was not in this fight
                km_affiliation[key] = (cid, corp_id, alliance_id)
                if is_core:
                    on_core_kills.add(key)
                ship = self.catalog.by_id(ship_id)
                if ship:
                    t = int(km.time.timestamp())
                    hull_obs.append((key, ship.name, t, t, None))
        for key in km_affiliation:
            if key not in actor_info:
                actor_info[key] = {"key": key, "kind": ActorKind.PILOT, "name": key[2:], "from_killmail": True}
        resolved = resolve.resolve_names(pilot_names | {key[2:] for key in km_affiliation})

        corp_ids, alliance_ids = set(), set()
        for rn in resolved.values():
            corp_ids.add(rn.corporation_id)
            alliance_ids.add(rn.alliance_id)
        for cid, corp_id, alliance_id in km_affiliation.values():
            corp_ids.add(corp_id)
            alliance_ids.add(alliance_id)
        corp_ids.discard(None)
        alliance_ids.discard(None)
        corps = resolve.corporations(corp_ids)
        alliance_ids.update(c.alliance_id for c in corps.values() if c.alliance_id)
        alliances = resolve.alliances(alliance_ids)
        identity = identify(actor_info, resolved, km_affiliation, corps, alliances, at)
        for log in logs:
            key = listener_keys[log.pk]
            if key in identity and log.listener_character_id:
                identity[key]["character_id"] = identity[key]["character_id"] or log.listener_character_id
        character_ids = {ident["character_id"] for ident in identity.values()} - {None}
        owned = CharacterOwnership.objects.filter(character__character_id__in=character_ids)
        owned_ids = set(owned.values_list("character__character_id", flat=True))
        return Identities(identity, killmail_links, km_names, on_core_kills, owned_ids)

    # persistence helpers ----------------------------------------------------------

    def _empty(self, started_version: int) -> Fight | None:
        fight = self.fight
        if not is_kept_when_empty(fight):
            fight.delete()
            return None
        FightData.objects.filter(fight=fight).delete()
        fight.participants.all().delete()
        fight.summary = {"empty": True}
        fight.built_version = started_version
        fight.save(update_fields=["summary", "built_version", "updated_at"])
        return fight

    def _take_over_edits(self) -> None:
        """Keep a title or system that was set while this ran. The next one to set either waits until this is saved."""
        edited = Fight.objects.select_for_update().filter(pk=self.fight.pk).first()
        if edited:
            for name in ("title", "title_is_manual", "system", "system_source"):
                setattr(self.fight, name, getattr(edited, name))

    def _save_sides(self, side_index: dict) -> dict[int, Side]:
        fight = self.fight
        orders = {0} | {s for s in side_index.values() if s is not None}
        existing = {s.order: s for s in fight.sides.all()}
        for order in sorted(orders):
            if order not in existing:
                name = "Friendly" if order == 0 else ("Hostile" if order == 1 else f"Hostile {order}")
                existing[order] = Side.objects.create(fight=fight, order=order, is_friendly=order == 0, name=name)
        return existing

    def _save_participants(
        self,
        actor_info,
        identity,
        side_index,
        sides,
        result,
        overrides,
        attributions,
        hulls,
        listener_keys,
        owned_ids,
    ):
        fight = self.fight
        wanted = {}
        for key, info in actor_info.items():
            kind = info.get("kind")
            if kind not in PARTY_KINDS and kind != ActorKind.SHIP_ONLY:
                continue
            wanted[key] = info
        existing = {p.key: p for p in fight.participants.all()}
        listener_set = set(listener_keys.values())
        rows = {}
        for key, info in wanted.items():
            ident = identity.get(key) or {"corp_ticker": info.get("corp"), "alliance_ticker": info.get("alliance")}
            side_order = side_index.get(key)
            group = result.group_of.get(key)
            participant = existing.get(key) or Participant(fight=fight, key=key)
            participant.kind = (
                info.get("kind") if info.get("kind") in Participant.Kind.values else Participant.Kind.PILOT
            )
            participant.name = (
                display_name(info) if info.get("kind") == ActorKind.SHIP_ONLY else info.get("name") or key
            )[:255]
            participant.character_id = ident.get("character_id")
            participant.corporation_id = ident.get("corp_id")
            participant.corporation_ticker = (ident["corp_ticker"] or "")[:10]
            participant.alliance_id = ident.get("alliance_id")
            participant.alliance_ticker = (ident["alliance_ticker"] or "")[:10]
            participant.side = sides.get(side_order) if side_order is not None else None
            participant.side_source = "manual" if key in overrides else "auto"
            participant.side_confidence = result.confidence.get(group, 0.0) if group else 0.0
            participant.hint = result.hints.get(group, "") if group and side_order is None else ""
            participant.has_log = key in listener_set
            participant.is_aa_member = bool(participant.character_id and participant.character_id in owned_ids)
            ships = [o.ship for o in hulls.intervals(key)]
            if info.get("kind") == ActorKind.SHIP_ONLY and info.get("ship"):
                ships = [info["ship"]]
            participant.ships = ", ".join(dict.fromkeys(ships))[:255]
            participant.attributed_to = None
            participant.attribution_source = ""
            participant.save()
            rows[key] = participant
        for key, (pilot_key, source) in attributions.items():
            if key in rows and pilot_key in rows:
                rows[key].attributed_to = rows[pilot_key]
                rows[key].attribution_source = source
                rows[key].save(update_fields=["attributed_to", "attribution_source"])
        fight.participants.exclude(key__in=list(rows)).delete()
        ParticipantShip.objects.filter(participant__fight=fight).delete()
        ship_rows = []
        for key, participant in rows.items():
            for obs in hulls.intervals(key):
                info = self.catalog.get(obs.ship)
                ship_rows.append(
                    ParticipantShip(
                        participant=participant,
                        type_id=info[0].type_id if info else None,
                        type_name=obs.ship[:100],
                        source=obs.source,
                        first_seen=_dt(obs.first),
                        last_seen=_dt(obs.last),
                    )
                )
        ParticipantShip.objects.bulk_create(ship_rows)

    def _link_victims(self):
        fight = self.fight
        by_character = {p.character_id: p for p in fight.participants.exclude(character_id__isnull=True)}
        for link in fight.fight_killmails.select_related("killmail"):
            participant = by_character.get(link.killmail.victim_character_id)
            if link.victim_participant_id != (participant.pk if participant else None):
                link.victim_participant = participant
                link.save(update_fields=["victim_participant"])

    def _save_system_and_title(self, engagements, start, sides):
        fight = self.fight
        if fight.system_source not in (Fight.SystemSource.MANUAL, Fight.SystemSource.ZKB):
            system, source, wspace = resolve.solar_system(zkb.system_of_kills(fight)), Fight.SystemSource.ZKB, False
            if system is None:
                name, wspace = system_from_logs(engagements)
                system, source = resolve.solar_system_by_name(name) if name else None, Fight.SystemSource.LOG
            if system:
                fight.system, fight.system_source = system, source
            elif wspace:
                fight.system, fight.system_source = None, Fight.SystemSource.WSPACE_UNKNOWN
            else:
                fight.system, fight.system_source = None, Fight.SystemSource.NONE
        if not fight.title_is_manual:
            fight.title = self._title(start, sides)

    def _group_label(self, side: Side | None) -> str | None:
        if side is None:
            return None
        counts = Counter()
        pilots = side.participants.filter(kind=Participant.Kind.PILOT).exclude(key__in=self.apart)
        for alliance, corp in pilots.values_list("alliance_ticker", "corporation_ticker"):
            label = alliance or corp
            if label:
                counts[label] += 1
        return counts.most_common(1)[0][0] if counts else None

    def _title(self, start: int, sides: dict[int, Side]) -> str:
        friendly_side = sides.get(0)
        # Side 1 can be empty: a side that a curator named keeps its number.
        labels = [self._group_label(sides[order]) for order in sorted(sides) if order]
        first, second, *_ = [label for label in labels if label] + ["Unknown"] * 2
        if friendly_side is None or friendly_side.participants.exists() or 1 not in sides:
            # Otherwise none of ours took part: the fight is named after the two largest other sides.
            second = first
            first = app_settings.FIGHTLOG_FRIENDLY_LABEL or self._group_label(friendly_side) or "Friendly"
        title = f"{_dt(start):%Y-%m-%d %H:%M} — {first} vs {second}"
        if self.fight.system:
            title += f" — {self.fight.system.name}"
        return title[:200]

    def _save_store(self, store: EventStore) -> None:
        fight = self.fight
        data, _ = FightData.objects.get_or_create(fight=fight)
        data.chunks.all().delete()
        size = app_settings.FIGHTLOG_STORE_CHUNK_EVENTS
        chunks = []
        for seq, begin in enumerate(range(0, len(store), size)):
            part = store.slice(begin, begin + size)
            part.actors, part.modules, part.meta = [], [], {}
            chunks.append(
                FightDataChunk(fight_data=data, seq=seq, store=part.encode(app_settings.FIGHTLOG_MAX_BLOB_BYTES))
            )
        FightDataChunk.objects.bulk_create(chunks)
        data.actors = {"actors": store.actors, "modules": store.modules}
        data.event_count = len(store)
        data.chunk_count = len(chunks)
        data.save()

    def _summary(
        self, store: EventStore, active: set, counted: set, listeners: set, offsets: dict, offset_evidence: dict
    ) -> dict:
        """``counted``: the keys of the pilots on this fight's kills or in its ``active`` logs."""
        from .analysis import participants_map

        fight = self.fight
        participants = participants_map(fight)
        friendly_side = fight.sides.filter(order=0).first()
        result = aggregate(
            store, participants, active, Perspective("side", str(friendly_side.pk) if friendly_side else "0"), 30
        )
        pilots = [p for p in fight.participants.filter(kind=Participant.Kind.PILOT) if p.key in counted]
        per_side = Counter(p.side_id for p in pilots)
        losses = Counter()
        isk = Counter()
        for link in fight.fight_killmails.filter(role="core").select_related("killmail", "victim_participant"):
            side_id = link.victim_participant.side_id if link.victim_participant else None
            losses[side_id] += 1
            isk[side_id] += link.killmail.total_value
        ours = {p.key for p in pilots if friendly_side and p.side_id == friendly_side.pk}
        return {
            "logs": len(active),
            "events": sum(log_id in active for log_id in store.column("log_id")),
            "pilots": {str(k): v for k, v in per_side.items()},
            "losses": {str(k): v for k, v in losses.items()},
            "isk_lost": {str(k): v for k, v in isk.items()},
            "coverage": {"logged": len(ours & listeners), "pilots": len(ours)},
            "totals": result["totals"],
            "offsets": {str(k): v for k, v in offsets.items()},
            "offset_evidence": offset_evidence,
        }


def rebuild_fight(fight_id: int) -> Fight | None:
    fight = Fight.objects.filter(pk=fight_id).first()
    if fight is None:
        return None
    if fight.built_version >= fight.data_version:
        return fight
    return FightRebuilder(fight).run()


def mark_stale(fight_ids) -> None:
    Fight.objects.filter(pk__in=list(fight_ids)).update(data_version=F("data_version") + 1)


__all__ = ["FightRebuilder", "merge_engagements", "rebuild_fight", "system_from_logs"]
