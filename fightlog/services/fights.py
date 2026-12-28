"""Small fight helpers shared by ingest, clustering, curation and tasks."""

from datetime import timedelta

from django.db import transaction
from django.db.models import F

from fightlog import app_settings
from fightlog.models import Engagement, Fight, FightChange

LONG_BREAK = timedelta(minutes=30)


def long_break() -> timedelta:
    """Without any log for longer than this, a fight is not going on. The setting may join logs further apart."""
    return max(LONG_BREAK, timedelta(seconds=app_settings.FIGHTLOG_MERGE_TOLERANCE_SECONDS))


def bump_versions(fight_ids) -> None:
    ids = [i for i in fight_ids if i]
    if ids:
        Fight.objects.filter(pk__in=ids).update(data_version=F("data_version") + 1)


def queue_rebuilds(fight_ids, countdown: int = 15, priority: int = 5) -> None:
    from fightlog.tasks import rebuild_fight

    ids = sorted({i for i in fight_ids if i})

    def send():
        for fight_id in ids:
            rebuild_fight.apply_async(args=[fight_id], countdown=countdown, priority=priority)

    transaction.on_commit(send)


def record_change(fight: Fight, user, action: str, curates: bool = True, **details) -> FightChange:
    """History entry. Any human edit makes the fight curated (no auto-merging)."""
    change = FightChange.objects.create(fight=fight, user=user, action=action, details=details)
    if curates and user is not None and not fight.is_curated:
        fight.is_curated = True
        Fight.objects.filter(pk=fight.pk).update(is_curated=True)
    return change


def can_curate(user) -> bool:
    """Curators delete, restore and purge fights, and are the only ones who see deleted fights."""
    return user.is_authenticated and user.has_perm("fightlog.basic_access") and user.has_perm("fightlog.curate_fights")


def can_view(user, fight: Fight) -> bool:
    return not fight.is_deleted or can_curate(user)


def can_edit(user, fight: Fight) -> bool:
    if not user.is_authenticated or not user.has_perm("fightlog.basic_access"):
        return False
    if fight.is_deleted:
        return False  # restore it first
    if user.has_perm("fightlog.curate_fights"):
        return True
    return fight.engagements.filter(log__uploads__user=user).exists()


def editable_fights(user):
    """The fights that ``can_edit`` lets a user with basic access edit."""
    fights = Fight.objects.filter(deleted_at__isnull=True)
    if user.has_perm("fightlog.curate_fights"):
        return fights
    return fights.filter(pk__in=Engagement.objects.filter(log__uploads__user=user).values("fight"))


def is_kept_when_empty(fight: Fight) -> bool:
    return (
        fight.is_curated
        or fight.title_is_manual
        or fight.discord_posts.exists()
        or bool(fight.notes)
        or fight.tags.exists()
    )
