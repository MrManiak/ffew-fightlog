"""Celery tasks (technical plan §4.2)."""

from datetime import timedelta

import requests
from celery import shared_task

from django.utils import timezone

from allianceauth.notifications import notify
from allianceauth.services.hooks import get_extension_logger
from allianceauth.services.tasks import QueueOnce

from fightlog import app_settings
from fightlog.locks import LockBusy, cache_lock, retry_conflicts
from fightlog.models import CombatLog, DiscordPost, Fight
from fightlog.parser import PARSER_VERSION

logger = get_extension_logger(__name__)

RECHECKS = (timedelta(hours=1), timedelta(hours=6), timedelta(hours=24))
JUST_CHECKED = timedelta(minutes=10)  # a recheck this soon after a check has nothing new to find


def _notify_uploaders(log: CombatLog, title: str, message: str, level: str = "danger") -> None:
    for upload in log.uploads.select_related("user"):
        notify(upload.user, title, message, level)


@shared_task(base=QueueOnce, once={"keys": ["log_id"], "graceful": True})
def process_log(log_id: int) -> None:
    from fightlog.services import ingest
    from fightlog.services.fights import queue_rebuilds

    log = CombatLog.objects.filter(pk=log_id).first()
    if log is None:
        return
    try:
        affected = retry_conflicts(ingest.process_log, log)
    except Exception as ex:  # noqa: BLE001 - report every failure to the uploader
        logger.exception("Processing log %s failed", log_id)
        CombatLog.objects.filter(pk=log_id).update(status=CombatLog.Status.FAILED, status_message=str(ex)[:255])
        _notify_uploaders(log, "Fight log processing failed", f"{log.listener_name}: {ex}")
        return
    if log.status in (CombatLog.Status.REJECTED, CombatLog.Status.FAILED):
        _notify_uploaders(log, "Fight log rejected", f"{log.listener_name}: {log.status_message}")
    queue_rebuilds(affected)


@shared_task(
    bind=True,
    base=QueueOnce,
    once={"keys": ["fight_id"], "graceful": True, "unlock_before_run": True},
    max_retries=None,
)
def rebuild_fight(self, fight_id: int) -> None:
    """Rebuild one fight. Uploads that land during a run queue exactly one follow-up."""
    from fightlog.services import zkb
    from fightlog.services.fights import bump_versions, queue_rebuilds
    from fightlog.services.rebuild import rebuild_fight as do_rebuild

    try:
        with cache_lock(f"rebuild-{fight_id}", timeout=900, blocking=False):
            fight = retry_conflicts(do_rebuild, fight_id)
    except LockBusy as ex:
        raise self.retry(countdown=10) from ex
    if fight is None:
        return
    # This fight's new kills or new window can make a kill its own that another fight has had so far.
    outdated = zkb.fights_with_kills_of(fight)
    retry_conflicts(bump_versions, outdated)
    queue_rebuilds(outdated, countdown=2)
    if not zkb.is_covered(fight):
        queue_check(fight)


def queue_check(fight: Fight) -> None:
    """Have a fight checked on zKillboard whose kills no finished check went by."""
    if not app_settings.FIGHTLOG_ZKB_ENABLED:
        return
    now = timezone.now()
    if fight.zkb_checked_at and now - fight.zkb_checked_at < JUST_CHECKED:
        # Uploads after a fight come one by one: wait a while, so that one check covers several.
        link_zkill.apply_async(args=[fight.pk, 0], countdown=300, priority=6)
    elif fight.end_at + RECHECKS[-1] < now:
        link_old_fights.apply_async(priority=8)
    else:
        link_zkill.apply_async(args=[fight.pk, 0], countdown=5, priority=6)


def _check_kills(fight: Fight, recheck: int = 0) -> None:
    """Look for a fight's kills on zKillboard, and have the fight rebuilt if they changed."""
    from fightlog.services import zkb
    from fightlog.services.fights import bump_versions, queue_rebuilds

    system_before = (fight.system_id, fight.system_source)
    with cache_lock(f"zkb-{fight.pk}", timeout=900, blocking=False):
        # Every check queues the next recheck, so several can be due at the same time. One is enough.
        is_repeat = recheck > 0 and zkb.is_covered(fight, since=timezone.now() - JUST_CHECKED)
        changed = 0 if is_repeat else retry_conflicts(zkb.link_fight, fight)
    fight.refresh_from_db()
    if changed or (fight.system_id, fight.system_source) != system_before:
        retry_conflicts(bump_versions, [fight.pk])
        queue_rebuilds([fight.pk], countdown=2)
    elif not zkb.is_covered(fight):
        # The logs changed during the check. A rebuild that ended meanwhile couldn't queue the next
        # check, because this one still held its place in the queue: have another rebuild do it.
        queue_rebuilds([fight.pk], countdown=2)


def _seconds_until(timestamp: float) -> int:
    return max(1, int(timestamp - timezone.now().timestamp()) + 1)


@shared_task(bind=True, base=QueueOnce, once={"keys": ["fight_id", "recheck"], "graceful": True}, max_retries=5)
def link_zkill(self, fight_id: int, recheck: int = 0) -> None:
    from fightlog.services import zkb

    if not app_settings.FIGHTLOG_ZKB_ENABLED:
        return
    fight = Fight.objects.filter(pk=fight_id).first()
    if fight is None or fight.is_deleted:
        return  # restoring a deleted fight queues this check again
    try:
        _check_kills(fight, recheck)
    except LockBusy as ex:  # this fight is being checked, or too many others wait for zKillboard
        raise self.retry(countdown=60, exc=ex)
    except zkb.ZkbRateLimited as ex:
        raise self.retry(countdown=_seconds_until(ex.retry_at))
    except requests.RequestException as ex:
        raise self.retry(countdown=300, exc=ex)
    now = timezone.now()
    for step, delay in enumerate(RECHECKS[recheck:], start=recheck + 1):
        if fight.end_at + delay > now:
            link_zkill.apply_async(args=[fight_id, step], eta=fight.end_at + delay, priority=6)
            break


@shared_task(base=QueueOnce, once={"graceful": True, "unlock_before_run": True}, acks_late=True)
def link_old_fights() -> None:
    """Check one of the fights that ended over a day ago, then queue the next run for the next one.

    An upgrade leaves every old fight to be checked, and restoring many deleted fights leaves
    several. If each had a task of its own, they would take all worker threads just to wait for
    their turn at zKillboard, and Alliance Auth's other tasks would get none. This way they take one
    thread, and after each fight everything else goes first.

    acks_late keeps a run in the queue until it has asked for the next one. If its worker crashes,
    Redis delivers it again within about an hour, and the checks go on.
    """
    from fightlog.services import zkb

    if not app_settings.FIGHTLOG_ZKB_ENABLED:
        return
    now, wait = timezone.now(), None
    try:
        with cache_lock("zkb-old-fights", timeout=900, blocking=False):
            fight = zkb.next_old_fight(ended_before=now - RECHECKS[-1], checked_before=now - JUST_CHECKED)
            if fight is None:
                return
            try:
                _check_kills(fight)
            except zkb.ZkbRateLimited as ex:
                wait = _seconds_until(ex.retry_at)
            except LockBusy:  # this fight is being checked, or too many others wait for zKillboard
                wait = 60
            except Exception as ex:  # noqa: BLE001 - one fight must not hold up the others
                logger.warning("Checking fight %s on zKillboard failed", fight.pk, exc_info=True)
                zkb.note_failure(fight)
                wait = 300 if isinstance(ex, requests.RequestException) else None
    except LockBusy:  # the run in progress may have looked for its next fight before this one was asked for
        wait = 10
    # Not self.retry(): celery-once lets any number of retries wait side by side.
    link_old_fights.apply_async(countdown=wait, priority=8)


@shared_task(bind=True, base=QueueOnce, once={"keys": ["post_id"], "graceful": True}, max_retries=5)
def post_fight_to_discord(self, post_id: int) -> None:
    from fightlog.services import discord

    post = DiscordPost.objects.select_related("fight", "webhook", "user").filter(pk=post_id).first()
    if post is None:
        return
    try:
        if post.fight.is_deleted:  # deleted while the post was queued or waiting for a retry
            post.status, post.error = DiscordPost.Status.FAILED, "The fight was deleted."
            post.save(update_fields=["status", "error"])
        else:
            discord.send(post)
    except discord.DiscordRateLimited as ex:
        raise self.retry(countdown=int(ex.retry_after) + 1)
    except requests.RequestException as ex:
        post.status, post.error = DiscordPost.Status.FAILED, str(ex)[:500]
        post.save(update_fields=["status", "error"])
    if post.user:
        if post.status == DiscordPost.Status.SENT:
            notify(post.user, "Fight posted to Discord", f"{post.fight.title} → {post.webhook.name}", "success")
        else:
            notify(post.user, "Discord post failed", f"{post.fight.title}: {post.error}", "danger")


@shared_task(base=QueueOnce)
def reparse_all() -> int:
    """Re-parse logs written by an older parser, including no-PvP logs still kept."""
    stale = CombatLog.objects.filter(parser_version__lt=PARSER_VERSION).exclude(status=CombatLog.Status.REJECTED)
    count = 0
    for log_id in stale.values_list("pk", flat=True):
        process_log.apply_async(args=[log_id], priority=8)
        count += 1
    return count


@shared_task(base=QueueOnce)
def purge_expired_logs() -> int:
    """Daily: delete no-PvP logs past their retention, and deleted fights past theirs. Returns logs deleted."""
    from fightlog.services.deletion import purge_expired_fights

    # Takes up checks that failed too often, or whose turn was lost.
    link_old_fights.apply_async(priority=8)
    _, per_model = CombatLog.objects.filter(status=CombatLog.Status.NO_PVP, purge_after__lt=timezone.now()).delete()
    return per_model.get("fightlog.CombatLog", 0) + purge_expired_fights().logs_deleted
