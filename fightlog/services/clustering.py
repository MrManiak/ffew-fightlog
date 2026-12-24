"""Engagement → fight assignment and automatic merging (technical plan §4.4)."""

from datetime import timedelta

from fightlog import app_settings
from fightlog.models import CombatLog, Engagement, Fight

from .fights import bump_versions


def _fight_keys(fight: Fight) -> set[str]:
    keys: set[str] = set()
    for actor_keys in fight.engagements.values_list("actor_keys", flat=True):
        keys.update(actor_keys or [])
    return keys


def _overlap(fight: Fight | Engagement, engagement) -> float:
    """Seconds a fight (or another engagement) and an engagement share (negative when they don't touch)."""
    lo = max(fight.start_at, engagement.start_at)
    hi = min(fight.end_at, engagement.end_at)
    return (hi - lo).total_seconds()


def _sharing(fights: list[Fight], keys: set[str], listener_key: str) -> list[tuple[int, Fight]]:
    """(shared pilot count, fight) for each fight that has a pilot in common with an engagement."""
    qualifying = []
    for fight in fights:
        fight_keys = _fight_keys(fight)
        shared = len(keys & fight_keys)
        if shared or listener_key in fight_keys:
            qualifying.append((shared, fight))
    return qualifying


def _qualifying(nearby: list[Fight], engagement, listener_key: str) -> list[tuple[int, Fight]]:
    """The fights an engagement belongs to: any number of visible ones, or a single deleted one."""
    keys = set(engagement.actor_keys or [])
    qualifying = _sharing([f for f in nearby if not f.is_deleted], keys, listener_key)
    if qualifying:
        return qualifying
    # A late log of a deleted fight joins it: it stays hidden and shares its fate.
    # Deleted fights are never merged, and never win over a visible fight with the same pilots.
    late = _sharing([f for f in nearby if f.is_deleted], keys, listener_key)
    if late:
        return [max(late, key=lambda sf: (sf[0], -sf[1].pk))]
    if nearby and not keys - {listener_key}:
        # An observer log (only third-party tackle, no named pilots): join the fight it shares the
        # most time with. Only time places it, so a deleted fight counts like any other here.
        return [(0, max(nearby, key=lambda f: (_overlap(f, engagement), not f.is_deleted)))]
    return []


def _deleted_home(engagement, previous: list[Engagement]) -> Fight | None:
    """The deleted fight this part of a log was in before it was parsed again, if it was in one.

    Without its engagements a fight has no pilots left to be recognised by, so a deleted fight with
    a single log would otherwise come back as a new, visible fight.
    """
    before = [e for e in previous if _overlap(e, engagement) >= 0]
    if not before or any(not e.fight.is_deleted for e in before):
        return None
    home = max(before, key=lambda e: _overlap(e, engagement)).fight
    return Fight.objects.get(pk=home.pk)  # its window may have grown with the engagement before this one


def assign_log_engagements(log: CombatLog, previous: list[Engagement] = ()) -> set[int]:
    """Put each unassigned engagement of a log into a fight. Returns affected fight IDs.

    ``previous``: the engagements the log had, with their fights, before it was parsed again.
    The caller holds the clustering lock and has opened a transaction.
    """
    tolerance = timedelta(seconds=app_settings.FIGHTLOG_MERGE_TOLERANCE_SECONDS)
    affected: set[int] = set()
    listener_key = f"p:{log.listener_name}"
    for engagement in log.engagements.filter(fight__isnull=True):
        home = _deleted_home(engagement, previous)
        if home:
            qualifying = [(0, home)]
        else:
            nearby = list(  # already within the merge tolerance
                Fight.objects.filter(
                    start_at__lte=engagement.end_at + tolerance, end_at__gte=engagement.start_at - tolerance
                )
            )
            qualifying = _qualifying(nearby, engagement, listener_key)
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
                from .curation import merge_fights

                fights = [f for _, f in qualifying]
                fight = merge_fights(fights, user=None)
        engagement.fight = fight
        engagement.save(update_fields=["fight"])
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
    bump_versions(affected)
    return affected


def refresh_window(fight: Fight) -> None:
    span = fight.engagements.order_by("start_at").values_list("start_at", "end_at")
    rows = list(span)
    if rows:
        fight.start_at = min(r[0] for r in rows)
        fight.end_at = max(r[1] for r in rows)
        fight.save(update_fields=["start_at", "end_at"])


__all__ = ["Engagement", "assign_log_engagements", "refresh_window"]
