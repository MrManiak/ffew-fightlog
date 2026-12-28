"""zKillboard linking (technical plan §6)."""

import hashlib
import json
import math
import time
from collections import Counter, defaultdict
from collections.abc import Callable
from datetime import datetime, timedelta
from datetime import timezone as dt_timezone

import requests

from django.core.cache import cache
from django.db import transaction
from django.db.models import F, Q
from django.utils import timezone
from django.utils.dateparse import parse_datetime
from django.utils.http import parse_http_date_safe

from allianceauth.services.hooks import get_extension_logger

from fightlog import __url__, __version__, app_settings
from fightlog.catalog import load_catalog
from fightlog.locks import cache_lock
from fightlog.models import (
    Engagement,
    Fight,
    FightChange,
    FightKillmail,
    FightRedirect,
    FriendlyEntity,
    Killmail,
    Participant,
)

from . import resolve
from .fights import bump_versions, long_break, queue_rebuilds

logger = get_extension_logger(__name__)

Span = tuple[datetime, datetime]  # from, until

ZKB_API = "https://zkillboard.com/api/"
# The only fight columns a check writes. It works on a copy loaded before several slow requests, so
# saving every column would undo a delete or an edit made meanwhile.
LINKED_FIELDS = ["zkb_window_start", "zkb_window_end", "zkb_checked_at", "zkb_coverage", "updated_at"]
USER_AGENT = f"ffew-fightlog/{__version__} (+{__url__})"
LAST_REQUEST_KEY = "fightlog-zkb-last-request"
RETRY_AT_KEY = "fightlog-zkb-retry-at"
CHECKING = "checking"  # the coverage while a check runs
MAX_FAILURES = 5  # after this many failed checks an old fight is left alone for a day
RETRY_AFTER = 10  # seconds to wait after a 429 that doesn't say how long
# Redis delivers a task that waits for over an hour a second time, so ask again well before that.
MAX_RETRY_AFTER = 1800
PAGE_SIZE = 200
MAX_PAGES = 5
CORE_BEFORE = timedelta(minutes=2)
CORE_AFTER = timedelta(minutes=5)


class ZkbRateLimited(RuntimeError):
    def __init__(self, retry_at: float):
        super().__init__(f"zKillboard rate limit until {retry_at}")
        self.retry_at = retry_at


def _retry_after(header: str | None) -> int:
    """How many seconds a Retry-After header asks to wait. It holds either a number of them or an HTTP date."""
    try:
        seconds = int(header or "")
    except ValueError:
        date = parse_http_date_safe(header or "")
        seconds = RETRY_AFTER if date is None else math.ceil(date - time.time())
    return min(max(seconds, 1), MAX_RETRY_AFTER)


def zkb_get(path: str) -> list[dict]:
    """GET one zKillboard API path, spacing requests across all workers."""
    retry_at = cache.get(RETRY_AT_KEY)
    if retry_at and retry_at > time.time():
        raise ZkbRateLimited(retry_at)
    with cache_lock("zkb", timeout=60, wait=120):
        last = cache.get(LAST_REQUEST_KEY) or 0.0
        wait = last + app_settings.FIGHTLOG_ZKB_REQUEST_DELAY_MS / 1000.0 - time.time()
        if wait > 0:
            time.sleep(wait)
        response = requests.get(
            ZKB_API + path.strip("/") + "/",
            headers={"User-Agent": USER_AGENT, "Accept-Encoding": "gzip", "Accept": "application/json"},
            timeout=(5, 30),
        )
        cache.set(LAST_REQUEST_KEY, time.time(), 3600)
    if response.status_code == 429:
        seconds = _retry_after(response.headers.get("Retry-After"))
        retry_at = time.time() + seconds
        cache.set(RETRY_AT_KEY, retry_at, seconds + 5)
        raise ZkbRateLimited(retry_at)
    response.raise_for_status()
    data = response.json()
    return data if isinstance(data, list) else []


def _km_time(km: dict) -> datetime | None:
    value = km.get("killmail_time")
    return parse_datetime(value) if value else None


def fetch_entity_kills(entity: str, entity_id: int, start: datetime, now: datetime) -> list[dict]:
    """Killmails involving an entity from shortly before ``start`` until now, paging until older than that."""
    out = []
    oldest_wanted = start - timedelta(minutes=app_settings.FIGHTLOG_ZKB_EXPANSION_MINUTES * 2 + 15)
    if now - oldest_wanted <= timedelta(days=7):
        seconds = (now - oldest_wanted).total_seconds()
        past = min(604800, max(3600, int(math.ceil(seconds / 3600.0)) * 3600))
        base = f"{entity}ID/{entity_id}/pastSeconds/{past}"
    else:
        base = f"{entity}ID/{entity_id}/year/{start.year}/month/{start.month}"
    for page in range(1, MAX_PAGES + 1):
        rows = zkb_get(f"{base}/page/{page}")
        out.extend(rows)
        times = [t for t in (_km_time(r) for r in rows) if t]
        if len(rows) < PAGE_SIZE or (times and min(times) < oldest_wanted):
            break
    return out


def fetch_system_kills(system_id: int, start: datetime, now: datetime) -> list[dict]:
    return fetch_entity_kills("solarSystem", system_id, start, now)


def _aoe_suspect(attacker: dict) -> bool:
    weapon, ship = attacker.get("weapon_type_id"), attacker.get("ship_type_id")
    if weapon and ship and weapon == ship:
        return True
    info = load_catalog().by_id(weapon)
    return bool(info and load_catalog().is_aoe(info.name))


def save_killmail(km: dict) -> Killmail | None:
    killmail_id = km.get("killmail_id")
    when = _km_time(km)
    if not killmail_id or not when:
        return None
    victim = km.get("victim") or {}
    zkb = km.get("zkb") or {}
    attackers = [
        {
            "character_id": a.get("character_id"),
            "corporation_id": a.get("corporation_id"),
            "alliance_id": a.get("alliance_id"),
            "ship_type_id": a.get("ship_type_id"),
            "weapon_type_id": a.get("weapon_type_id"),
            "damage_done": a.get("damage_done", 0),
            "final_blow": bool(a.get("final_blow")),
            "aoe_suspect": _aoe_suspect(a),
        }
        for a in km.get("attackers") or []
    ]
    obj, _ = Killmail.objects.update_or_create(
        id=killmail_id,
        defaults={
            "hash": zkb.get("hash", "")[:64],
            "time": when,
            "solar_system_id": km.get("solar_system_id"),
            "victim_character_id": victim.get("character_id"),
            "victim_corporation_id": victim.get("corporation_id"),
            "victim_alliance_id": victim.get("alliance_id"),
            "victim_ship_type_id": victim.get("ship_type_id"),
            "total_value": float(zkb.get("totalValue") or 0.0),
            "is_npc": bool(zkb.get("npc")),
            "is_solo": bool(zkb.get("solo")),
            "attackers": attackers,
        },
    )
    return obj


def _characters(km: dict) -> set[int]:
    ids = {a.get("character_id") for a in km.get("attackers") or []}
    ids.add((km.get("victim") or {}).get("character_id"))
    ids.discard(None)
    return ids


def _related_reach(first: datetime, last: datetime, others: list[datetime]) -> tuple[datetime, datetime]:
    """How far out related kills are taken: a margin past the core window, and in the next round past those found.

    The limits are set once per round. If each kill moved them, one round would follow a whole evening of kills.
    """
    margin = timedelta(minutes=app_settings.FIGHTLOG_ZKB_EXPANSION_MINUTES)
    reach = first, last
    for _ in range(app_settings.FIGHTLOG_ZKB_EXPANSION_ROUNDS):
        reach = first - margin, last + margin
        found = [when for when in others if reach[0] <= when <= reach[1]]
        first, last = min([first, *found]), max([last, *found])
    return reach


def _core_windows(start: datetime, end: datetime, spans) -> list[Span]:
    """When a kill is one of the fight's own: from shortly before it to shortly after, without its long breaks.

    A merge can join fights that are hours apart. What their pilots did in between belongs to other fights.
    """
    windows, until = [], None
    for first, last in sorted(spans):
        # The fight's start and end have the clock offsets in them, so they can lie within a short stretch or past it.
        if until and first - until > long_break() and start < first and until < end:
            windows.append((start - CORE_BEFORE, until + CORE_AFTER))
            start = first
        until = max(until or last, last)
    return [*windows, (start - CORE_BEFORE, end + CORE_AFTER)]


def _is_in(when: datetime, windows: list[Span]) -> bool:
    return any(first <= when <= last for first, last in windows)


def select_kills(kms: list[dict], participant_ids: set[int], windows: list[Span]):
    """(core, related, system_id) per technical plan §6 steps 3–5, for a fight's core windows."""
    by_id = {km["killmail_id"]: km for km in kms if km.get("killmail_id") and _km_time(km)}
    core = {
        kid: km
        for kid, km in by_id.items()
        if _is_in(_km_time(km), windows) and len(_characters(km) & participant_ids) >= 2
    }
    systems = Counter(km.get("solar_system_id") for km in core.values() if km.get("solar_system_id"))
    system_id = systems.most_common(1)[0][0] if systems else None
    related = {kid: km for kid, km in core.items() if system_id and km.get("solar_system_id") != system_id}
    for kid in related:
        core.pop(kid)
    others = {
        kid: km
        for kid, km in by_id.items()
        if kid not in core and kid not in related and len(_characters(km) & participant_ids) >= 2
    }
    times = [_km_time(km) for km in others.values()]
    reach = [_related_reach(*window, times) for window in windows]
    related.update({kid: km for kid, km in others.items() if _is_in(_km_time(km), reach)})
    return core, related, system_id


def _seed_entities(fight: Fight) -> list[tuple[str, int]]:
    """Our largest alliances and corporations, then single pilots.

    An alliance with as many pilots elsewhere is not ours, even if one of its pilots is registered here or was moved
    to our side. Its kills in other places would outnumber those of the fight and decide the system.
    """
    pilots = fight.participants.filter(kind=Participant.Kind.PILOT)
    rows = list(pilots.values_list("alliance_id", "corporation_id", "side__order"))
    balance = Counter()
    for *ids, order in rows:
        balance.update(dict.fromkeys(ids, 1 if order == 0 else -1))
    listed = set(FriendlyEntity.objects.values_list("entity_id", flat=True))  # a corporation can be, on its own
    alliances, corps = Counter(), Counter()
    for alliance_id, corp_id, order in rows:
        with_us = alliance_id is None or balance[alliance_id] > 0
        if order == 0 and alliance_id and with_us:
            alliances[alliance_id] += 1
        if order == 0 and corp_id and balance[corp_id] > 0 and (with_us or corp_id in listed):
            corps[corp_id] += 1
    seeds = [("alliance", alliance_id) for alliance_id, _ in alliances.most_common(2)]
    seeds += [("corporation", corp_id) for corp_id, _ in corps.most_common(2)]
    known = pilots.exclude(character_id__isnull=True)
    for character_id in known.order_by("-has_log", "name").values_list("character_id", flat=True):
        seeds.append(("character", character_id))
    unique = list(dict.fromkeys(seeds))
    return unique[: app_settings.FIGHTLOG_ZKB_MAX_ENTITY_QUERIES]


def _in_fight(km: dict, windows: list[Span], system_id: int, participant_ids: set[int]) -> bool:
    """A system kill inside the fight's core windows that involves at least one participant."""
    when = _km_time(km)
    return bool(
        when and _is_in(when, windows) and km.get("solar_system_id") == system_id and _characters(km) & participant_ids
    )


def coverage(fight: Fight) -> str:
    """Fingerprint of the logs in a fight and the stretch each one covers.

    Not of its pilots: the kills a check links add some, so every check would ask for another one.
    """
    return _fingerprint(fight.engagements.values_list("log_id", "start_at", "end_at"))


def _fingerprint(spans) -> str:
    rows = sorted([log_id, int(start.timestamp()), int(end.timestamp())] for log_id, start, end in spans)
    return hashlib.sha1(json.dumps(rows).encode()).hexdigest()


def is_covered(fight: Fight, since: datetime | None = None) -> bool:
    """Whether a finished check went by the logs the fight has now, and was started after ``since`` if given."""
    checked = Fight.objects.filter(pk=fight.pk, zkb_checked_at__isnull=False, zkb_coverage=coverage(fight))
    if since:
        checked = checked.filter(zkb_checked_at__gt=since)
    return checked.exists()


def _failures_key(fight_id: int) -> str:
    return f"fightlog-zkb-failures-{fight_id}"


def note_failure(fight: Fight) -> None:
    """A check failed: next_old_fight puts this fight behind the others, and leaves it out after MAX_FAILURES."""
    key = _failures_key(fight.pk)
    cache.set(key, cache.get(key, 0) + 1, 86400)


def next_old_fight(ended_before: datetime, checked_before: datetime) -> Fight | None:
    """The next fight that ended before a time and has logs that no finished check went by.

    Fights that were never checked come first, because somebody has just uploaded those. Then the
    latest. A fight that is due for a rebuild is left out: the rebuild asks for the check again.
    """
    fights = Fight.objects.filter(
        deleted_at__isnull=True, end_at__lt=ended_before, built_version__gte=F("data_version")
    ).exclude(zkb_checked_at__gte=checked_before)
    spans = defaultdict(list)
    rows = Engagement.objects.filter(fight__in=fights.values("pk")).values_list("fight", "log_id", "start_at", "end_at")
    for fight_id, *span in rows:
        spans[fight_id].append(span)
    failures = cache.get_many([_failures_key(pk) for pk in spans])
    waiting = []
    for pk, covered, checked_at, end_at in fights.values_list("pk", "zkb_coverage", "zkb_checked_at", "end_at"):
        failed = failures.get(_failures_key(pk), 0)
        if pk in spans and failed < MAX_FAILURES and (checked_at is None or covered != _fingerprint(spans[pk])):
            waiting.append((failed, checked_at is not None, -end_at.timestamp(), pk))
    return Fight.objects.filter(pk=min(waiting)[-1]).first() if waiting else None


def _coverage_at_start(fight: Fight) -> str:
    """What a check that starts now covers. Blank while a rebuild is due: the pilots are then older than the logs."""
    logs = coverage(fight)  # read first, so that a log added in between counts as not covered
    is_built = Fight.objects.filter(pk=fight.pk, built_version__gte=F("data_version")).exists()
    return logs if is_built else ""


def _log_spans(fight_ids) -> dict[int, list[tuple[datetime, datetime]]]:
    """The stretches of log per fight, straight from the logs. A merged fight can have gaps between them.

    A fight's own start and end move by the clock offsets each rebuild estimates. Two fights that
    decide at different times whose a kill is would then not always agree.
    """
    spans = defaultdict(list)
    rows = Engagement.objects.filter(fight__in=fight_ids).values_list("fight", "start_at", "end_at")
    for fight_id, start, end in rows:
        spans[fight_id].append((start, end))
    return dict(spans)


def _split_halves(fight: Fight) -> set[int]:
    """The fights split off this one, or that it was split off from, however many splits and merges away."""
    found, todo = {fight.pk}, {fight.pk}
    while todo:
        splits = FightChange.objects.filter(fight__in=todo, action=FightChange.Action.SPLIT)
        todo = {d.get("new_fight") or d.get("from_fight") for d in splits.values_list("details", flat=True)}
        todo |= set(FightRedirect.objects.filter(old_id__in=todo - {None}).values_list("fight", flat=True))
        todo -= found | {None}
        found |= todo
    return found - {fight.pk}


def _closeness(when: datetime, spans: list[tuple[datetime, datetime]]) -> tuple[int, timedelta]:
    """Smaller is closer: during a stretch of log, best a short one, then inside its core window, then by the time
    in between."""

    def to(start: datetime, end: datetime) -> tuple[int, timedelta]:
        apart = max(start - when, when - end, timedelta())
        if not apart:
            return 0, end - start
        return (1 if start - CORE_BEFORE <= when <= end + CORE_AFTER else 2), apart

    return min(to(*span) for span in spans)


def _named_in_logs(fight_ids) -> dict[int, set[int]]:
    """The characters that each fight's own logs name. Its participants include those only its kills show."""
    keys, found = defaultdict(set), defaultdict(set)
    rows = Engagement.objects.filter(fight__in=fight_ids).values_list("fight", "actor_keys", "log__listener_name")
    for fight_id, actor_keys, listener in rows:
        keys[fight_id].update(actor_keys or [], [f"p:{listener}"])
    pilots = Participant.objects.filter(fight__in=fight_ids, character_id__isnull=False)
    for fight_id, key, character_id in pilots.values_list("fight", "key", "character_id"):
        if key in keys[fight_id]:
            found[fight_id].add(character_id)
    return found


def _pilots_on(killmail_ids) -> dict[int, set[int]]:
    rows = Killmail.objects.filter(pk__in=killmail_ids).values_list("pk", "victim_character_id", "attackers")
    return {pk: {victim, *(a.get("character_id") for a in attackers)} - {None} for pk, victim, attackers in rows}


def kills_of_others(fight: Fight) -> Callable[[int, datetime, str], bool]:
    """A test, by killmail ID, time and role here, for the kills that belong to another fight instead of this one.

    Several fights can come from the same logs: the halves of a split, or two fights of one evening.
    A kill that isn't during this fight belongs to such another fight if that one has it and is closer
    to it. Where that fight only has it as related, it counts nowhere else, so it stays here too.
    Halves of a split share no related kills either. Deleted fights count like the others, or their
    kills would move to the fight that is left.
    """
    halves = _split_halves(fight)
    same_logs = Engagement.objects.filter(log__in=fight.engagements.values("log")).values_list("fight", flat=True)
    spans = _log_spans({fight.pk, *halves, *same_logs} - {None})
    own = spans.pop(fight.pk, None)
    links = FightKillmail.objects.filter(Q(role=FightKillmail.Role.CORE) | Q(fight__in=halves), fight__in=list(spans))
    holders = defaultdict(list)
    for other, killmail_id, role in links.values_list("fight_id", "killmail_id", "role"):
        holders[killmail_id].append((other, role))
    pilots, named = _pilots_on(list(holders)), _named_in_logs([fight.pk, *spans])

    def is_theirs(killmail_id: int, when: datetime, role: str) -> bool:
        ours = _closeness(when, own) if own else (0, timedelta())
        # A half that only has it as related doesn't count it, so a core kill stays here.
        others = [pk for pk, theirs in holders.get(killmail_id, []) if theirs in (FightKillmail.Role.CORE, role)]
        knows = {pk: len(pilots.get(killmail_id, set()) & named[pk]) > 1 for pk in (fight.pk, *others)}
        for pk in others:
            if pk not in halves and knows[pk] != knows[fight.pk]:
                # One of the two only shares the system and one pilot with the kill, whatever the time says.
                if knows[pk]:
                    return True
            elif (ours[0] or pk in halves) and (*_closeness(when, spans[pk]), pk) < (*ours, fight.pk):
                return True
        return False

    return is_theirs


def _hand_back(fight: Fight, killmail_ids: list[int]) -> None:
    """Have the fights around checked again for kills that stopped counting here, if they count nowhere else.

    One of them may have given such a kill to this fight, and would not ask for it again by itself.
    """
    counted = FightKillmail.objects.filter(role=FightKillmail.Role.CORE).values("killmail")
    times = list(Killmail.objects.filter(pk__in=killmail_ids).exclude(pk__in=counted).values_list("time", flat=True))
    if not times:
        return
    logs = fight.engagements.values("log")
    same_logs = Engagement.objects.filter(log__in=logs).values_list("fight", flat=True)
    spans = _log_spans({*_split_halves(fight), *same_logs} - {None, fight.pk})
    near = [pk for pk, stretches in spans.items() if any(_closeness(when, stretches)[0] < 2 for when in times)]
    Fight.objects.filter(pk__in=near).update(zkb_coverage="")
    bump_versions(near)
    queue_rebuilds(near, countdown=2)


def fights_with_kills_of(fight: Fight) -> list[int]:
    """The fights that still have a kill of this fight although it is no longer theirs. A rebuild drops it."""
    shared = defaultdict(list)
    links = FightKillmail.objects.filter(killmail__fight_links__fight=fight).exclude(fight=fight)
    for other, *kill in links.values_list("fight", "killmail_id", "killmail__time", "role"):
        shared[other].append(kill)
    out = []
    for other in Fight.objects.filter(pk__in=list(shared)):
        is_theirs = kills_of_others(other)
        if any(is_theirs(*kill) for kill in shared[other.pk]):
            out.append(other.pk)
    return out


def system_of_kills(fight: Fight) -> int | None:
    """The system the last check found, also when it was not saved because somebody had set another one."""
    core = fight.fight_killmails.filter(role=FightKillmail.Role.CORE, killmail__solar_system_id__isnull=False)
    systems = Counter(core.order_by("killmail").values_list("killmail__solar_system_id", flat=True))
    return systems.most_common(1)[0][0] if systems else None


def drop_stray_kills(fight: Fight) -> None:
    """Unlink the kills that are no longer this fight's, after a split or when it lost logs.

    Only their time counts. That a check didn't return a kill says nothing: its queries are capped.
    """
    spans = _log_spans([fight.pk]).get(fight.pk)
    if spans is None:
        return
    is_theirs = kills_of_others(fight)
    links = list(fight.fight_killmails.values_list("pk", "killmail_id", "killmail__time", "role"))
    stray, ours = [], []
    for pk, killmail_id, when, role in links:
        if is_theirs(killmail_id, when, role):
            stray.append(pk)
        else:
            ours.append((pk, when, role))
    # The check went by the fight's start and end, which are off from the logs by their clock offsets.
    slack = timedelta(seconds=app_settings.FIGHTLOG_CLOCK_OFFSET_SEARCH_SECONDS)
    start, end = min(start for start, _ in spans), max(end for _, end in spans)
    windows = [(first - slack, last + slack) for first, last in _core_windows(start, end, spans)]
    related = [when for _, when, role in ours if role == FightKillmail.Role.RELATED]
    reach = [_related_reach(*window, related) for window in windows]
    stray += [pk for pk, when, _ in ours if not _is_in(when, reach)]
    outside = [pk for pk, when, _ in ours if not _is_in(when, windows)]
    with transaction.atomic():
        fight.fight_killmails.filter(pk__in=stray).delete()
        fight.fight_killmails.filter(pk__in=outside).update(role=FightKillmail.Role.RELATED)
        let_go = {*stray, *outside}
        _hand_back(fight, [kid for pk, kid, _, role in links if pk in let_go and role == FightKillmail.Role.CORE])


def link_fight(fight: Fight, now: datetime | None = None) -> int:
    """Find and store this fight's killmails. Returns how many links are new or changed their role."""
    now = now or timezone.now()
    covered = _coverage_at_start(fight)
    Fight.objects.filter(pk=fight.pk).update(zkb_coverage=CHECKING)
    participant_ids = set(fight.participants.exclude(character_id__isnull=True).values_list("character_id", flat=True))
    kms: dict[int, dict] = {}
    for entity, entity_id in _seed_entities(fight):
        for km in fetch_entity_kills(entity, entity_id, fight.start_at, now):
            if km.get("killmail_id"):
                kms[km["killmail_id"]] = km
    is_theirs = kills_of_others(fight)
    as_core, as_related = FightKillmail.Role.CORE, FightKillmail.Role.RELATED
    candidates = [km for kid, km in kms.items() if _km_time(km) and not is_theirs(kid, _km_time(km), as_core)]
    windows = _core_windows(fight.start_at, fight.end_at, _log_spans([fight.pk]).get(fight.pk, []))
    core, related, system_id = select_kills(candidates, participant_ids, windows)
    related = {kid: km for kid, km in related.items() if not is_theirs(kid, _km_time(km), as_related)}
    if system_id:
        # The pilots on these kills took part too. A recheck would know them, but an old fight gets none.
        known_ids = participant_ids.union(*(_characters(km) for km in core.values()))
        for km in fetch_system_kills(system_id, fight.start_at, now):
            kid = km.get("killmail_id")
            if not kid or kid in core or kid in related or not _in_fight(km, windows, system_id, known_ids):
                continue
            if not is_theirs(kid, _km_time(km), as_core):
                core[kid] = km
    changed, let_go = 0, []
    with transaction.atomic():
        # An edit made during the requests counts, not what the fight looked like before them.
        current = Fight.objects.select_for_update().filter(pk=fight.pk).values("zkb_coverage", "system_source").first()
        existing = set(fight.fight_killmails.values_list("killmail_id", flat=True))
        for role, group in (("core", core), ("related", related)):
            for kid, km in group.items():
                obj = save_killmail(km)
                if obj is None:
                    continue
                link, created = FightKillmail.objects.get_or_create(fight=fight, killmail=obj, defaults={"role": role})
                if not created and link.role != role:
                    link.role = role
                    link.save(update_fields=["role"])
                    changed += 1
                    let_go += [kid] if role == "related" else []
                changed += int(created and kid not in existing)
        times = [_km_time(km) for km in list(core.values()) + list(related.values())]
        fight.zkb_window_start = min(times) if times else None
        fight.zkb_window_end = max(times) if times else None
        fight.zkb_checked_at = now
        # Blank by now if another fight gave a kill back meanwhile: this check still went by the old state.
        fight.zkb_coverage = covered if current and current["zkb_coverage"] == CHECKING else ""
        fields = list(LINKED_FIELDS)
        if system_id and current and current["system_source"] != Fight.SystemSource.MANUAL:
            system = resolve.solar_system(system_id)
            if system:
                fight.system, fight.system_source = system, Fight.SystemSource.ZKB
                fields += ["system", "system_source"]
        fight.save(update_fields=fields)
        _hand_back(fight, let_go)
    return changed


def epoch_to_dt(epoch: int) -> datetime:
    return datetime.fromtimestamp(epoch, tz=dt_timezone.utc)
