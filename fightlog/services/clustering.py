"""Engagement → fight assignment and automatic merging (technical plan §4.4)."""

from dataclasses import dataclass
from datetime import datetime, timedelta

from fightlog import app_settings
from fightlog.models import CombatLog, Engagement, Fight

from .fights import bump_versions, is_kept_when_empty, long_break


def _fight_keys(fight: Fight) -> tuple[set[str], set[str]]:
    """The keys of the pilots in a fight's PvP events, and those of its listeners, who may have only watched."""
    keys: set[str] = set()
    listeners: set[str] = set()
    for actor_keys, listener in fight.engagements.values_list("actor_keys", "log__listener_name"):
        keys.update(actor_keys or [])
        listeners.add(f"p:{listener}")
    return keys, listeners


def _overlap(fight: Fight, engagement) -> float:
    """Seconds a fight and an engagement share (negative when they don't touch)."""
    lo = max(fight.start_at, engagement.start_at)
    hi = min(fight.end_at, engagement.end_at)
    return (hi - lo).total_seconds()


def _has_log_near(fight: Fight, engagement, reach: timedelta) -> bool:
    """Whether a log of the fight is within ``reach`` of an engagement. A merge can join fights that are hours apart.

    A fight without logs has only its start and end to go by.
    """
    logs = fight.engagements.all()
    near = logs.filter(start_at__lte=engagement.end_at + reach, end_at__gte=engagement.start_at - reach)
    return near.exists() or not logs.exists()


def _sharing(fights: list[Fight], keys: set[str], listener_key: str) -> list[tuple[int, Fight]]:
    """(shared pilot count, fight) for each fight that has a pilot in common with an engagement.

    Somebody who only watched counts too when the other of the two names them.
    """
    qualifying = []
    for fight in fights:
        fight_keys, listeners = _fight_keys(fight)
        shared = len(keys & fight_keys)
        if shared or listener_key in fight_keys or keys & listeners:
            qualifying.append((shared, fight))
    return qualifying


def _qualifying(nearby: list[Fight], engagement, listener_key: str, before=()) -> list[tuple[int, Fight]]:
    """The fights an engagement belongs to: any number of visible ones, or a single deleted one.

    ``before``: the visible fights it was in until its log was parsed again. They always qualify:
    without this log, a fight may have no pilots left to be recognised by.
    """
    keys = set(engagement.actor_keys or [])
    tolerance = timedelta(seconds=app_settings.FIGHTLOG_MERGE_TOLERANCE_SECONDS)
    # A merged fight can have a break at this time. It comes after the fights that have a log then.
    close = [f for f in nearby if _has_log_near(f, engagement, tolerance)]
    qualifying = _sharing([f for f in close if not f.is_deleted], keys, listener_key)
    found = {f.pk for _, f in qualifying}
    qualifying += [(0, f) for f in before if f.pk not in found]
    qualifying = qualifying or _sharing([f for f in nearby if not f.is_deleted], keys, listener_key)
    if qualifying:
        return qualifying
    # A late log of a deleted fight joins it: it stays hidden and shares its fate.
    # Deleted fights are never merged, and never win over a visible fight with the same pilots.
    late = _sharing([f for f in close if f.is_deleted], keys, listener_key)
    late = late or _sharing([f for f in nearby if f.is_deleted], keys, listener_key)
    if late:
        return [max(late, key=lambda sf: (sf[0], -sf[1].pk))]
    if nearby and not keys - {listener_key}:
        # An observer log (only third-party tackle, no named pilots): join the fight it shares the
        # most time with. Only time places it, so a deleted fight counts like any other here.
        return [(0, max(close or nearby, key=lambda f: (_overlap(f, engagement), not f.is_deleted)))]
    return []


@dataclass
class Home:
    """Where a stretch of a log was before the log was parsed again."""

    start_at: datetime
    fight_ids: list[int]
    stays: bool  # it goes back whatever else is nearby; otherwise its fights are candidates like any other


def _current(fight_id: int) -> Fight | None:
    """A fight by the ID it had a moment ago: it may have been merged into another one since."""
    fight = Fight.objects.filter(pk=fight_id).first()
    return fight or Fight.objects.filter(redirects__old_id=fight_id).first()


def homes_before(start_at: datetime, end_at: datetime, previous: list[Engagement], names=()) -> list[Home]:
    """The homes of a freshly parsed stretch of a log, in order of time. Each lasts until the next one starts.

    ``previous``: the engagements the log had until now, in order of time.
    ``names``: the pilot keys read in the stretch.

    A stretch over parts of different fights has one home per part when any of these fights was
    edited, posted or deleted, so that a split, a move or a deleted half survives. Fights nobody
    touched make up one home: the stretch shows that they belong together.
    """
    parts: list[tuple[datetime, Fight]] = []
    for engagement in previous:
        if engagement.start_at <= end_at and engagement.end_at >= start_at:
            fight = _current(engagement.fight_id)
            if fight and not (parts and parts[-1][1] == fight):
                parts.append((engagement.start_at, fight))
    fights = {fight.pk: fight for _, fight in parts}
    if any(fight.is_deleted or is_kept_when_empty(fight) for fight in fights.values()):
        return [Home(at, [fight.pk], stays=True) for at, fight in parts]
    # A stretch that got no longer connects its fight to nothing new. A longer copy only adds to the end.
    longer = all(engagement.end_at < end_at for engagement in previous if engagement.start_at <= end_at)
    # Unless a newer parser reads pilots in it that the older one missed, and no other log is in its fight.
    known = {key for engagement in previous for key in engagement.actor_keys or ()}
    renamed = not known.issuperset(names) and not any(fight.engagements.exists() for fight in fights.values())
    return [Home(start_at, list(fights), stays=len(fights) == 1 and not longer and not renamed)]


def assign_log_engagements(log: CombatLog, homes: dict[int, Home] | None = None) -> set[int]:
    """Put each unassigned engagement of a log into a fight. Returns affected fight IDs.

    ``homes``: by engagement ID, where it was before the log was parsed again.
    The caller holds the clustering lock and has opened a transaction.
    """
    from .curation import merge_fights

    tolerance = timedelta(seconds=app_settings.FIGHTLOG_MERGE_TOLERANCE_SECONDS)
    affected: set[int] = set()
    left: dict[int, int] = {}  # a fight that lost an engagement → the fight that got it
    listener_key = f"p:{log.listener_name}"
    homes = {pk: home for pk, home in (homes or {}).items() if home.fight_ids}
    # Those with a home first: until they are back, their fights can't be recognised by the others.
    for engagement in sorted(log.engagements.filter(fight__isnull=True), key=lambda e: e.pk not in homes):
        home = homes.get(engagement.pk)
        before = [fight for fight in map(_current, home.fight_ids) if fight] if home else []
        if before and home.stays:
            qualifying = [(0, before[0])]
        else:
            fights = Fight.objects.filter(  # already within the merge tolerance
                start_at__lte=engagement.end_at + tolerance, end_at__gte=engagement.start_at - tolerance
            )
            # In a long break of a merged fight, something else was going on.
            nearby = [fight for fight in fights if _has_log_near(fight, engagement, long_break())]
            qualifying = _qualifying(nearby, engagement, listener_key, before)
        if not qualifying:
            fight = Fight.objects.create(
                title=f"Fight {engagement.start_at:%Y-%m-%d %H:%M}",
                start_at=engagement.start_at,
                end_at=engagement.end_at,
            )
        elif len(qualifying) == 1:
            fight = qualifying[0][1]
        else:
            curated = [(s, f) for s, f in qualifying if f.is_curated]
            if curated:
                fight = max(curated, key=lambda sf: (sf[0], -sf[1].pk))[1]
            else:
                fight = merge_fights([f for _, f in qualifying], user=None)
        engagement.fight = fight
        engagement.save(update_fields=["fight"])
        left.update({f.pk: fight.pk for f in before if f != fight})
        changed = False
        if engagement.start_at < fight.start_at:
            fight.start_at = engagement.start_at
            changed = True
        if engagement.end_at > fight.end_at:
            fight.end_at = engagement.end_at
            changed = True
        if changed:
            fight.save(update_fields=["start_at", "end_at"])
        affected.add(fight.pk)
    for old_id, fight_id in left.items():
        # A curated fight took the last part of an unedited one, whose link has to lead there now.
        empty = Fight.objects.filter(pk=old_id, engagements__isnull=True).first()
        if empty:
            merge_fights([_current(fight_id), empty], user=None)
    bump_versions(affected)
    return affected


def refresh_window(fight: Fight) -> None:
    span = fight.engagements.order_by("start_at").values_list("start_at", "end_at")
    rows = list(span)
    if rows:
        fight.start_at = min(r[0] for r in rows)
        fight.end_at = max(r[1] for r in rows)
        fight.save(update_fields=["start_at", "end_at"])


__all__ = ["Engagement", "Home", "assign_log_engagements", "homes_before", "refresh_window"]
