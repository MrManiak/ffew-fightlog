"""Celery tasks (technical plan §4.2)."""

from datetime import timedelta

import requests
from celery import shared_task

from django.db import InterfaceError, OperationalError, close_old_connections
from django.db.models import F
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
PASSING_ERRORS = (LockBusy, OperationalError, InterfaceError)  # the same work can succeed a little later
# Seconds to wait after a passing error, once per retry. Together longer than a worker that crashed
# while it assigned a log to its fights holds up the others (300 s).
RETRY_DELAYS = (30, 120, 300)
# What ESI didn't answer is asked again after as long as it has been missing, within these limits (seconds). A
# waiting task must run within an hour, or Redis delivers it twice. Then the daily task has another go.
LOOKUP_WAIT = (300, 2700)
LOOKUP_GIVE_UP = 6 * 3600


def _notify_uploaders(log: CombatLog, title: str, message: str, level: str = "danger") -> None:
    for upload in log.uploads.select_related("user"):
        notify(upload.user, title, message, level)


@shared_task(bind=True, base=QueueOnce, once={"keys": ["log_id"], "graceful": True}, max_retries=len(RETRY_DELAYS))
def process_log(self, log_id: int) -> None:
    from fightlog.services import ingest
    from fightlog.services.fights import queue_rebuilds

    try:
        log = CombatLog.objects.filter(pk=log_id).first()
        if log is None:
            return
        affected = retry_conflicts(ingest.process_log, log)
    except Exception as ex:  # noqa: BLE001 - report every failure to the uploader
        retries = self.request.retries
        if isinstance(ex, PASSING_ERRORS) and retries < len(RETRY_DELAYS):
            # The log stays "parsing", and celery-once keeps further runs for it out until the last one ends.
            raise self.retry(countdown=RETRY_DELAYS[retries], exc=ex)
        logger.exception("Processing log %s failed", log_id)
        close_old_connections()  # the error may have been the loss of this one
        log = ingest.mark_failed(log_id)
        if log:
            _notify_uploaders(log, "Fight log processing failed", f"{log.listener_name}: {log.status_message}")
        return
    if log.status in (CombatLog.Status.REJECTED, CombatLog.Status.FAILED):
        _notify_uploaders(log, "Fight log rejected", f"{log.listener_name}: {log.status_message}")
    queue_rebuilds(affected)


def _rebuild(fight_id: int) -> None:
    from fightlog.services import zkb
    from fightlog.services.fights import bump_versions, queue_rebuilds
    from fightlog.services.rebuild import rebuild_fight as do_rebuild

    with cache_lock(f"rebuild-{fight_id}", timeout=900, blocking=False):
        fight = retry_conflicts(do_rebuild, fight_id)
    if fight is None:
        return
    # This fight's new kills or new window can make a kill its own that another fight has had so far.
    outdated = zkb.fights_with_kills_of(fight)
    retry_conflicts(bump_versions, outdated)
    queue_rebuilds(outdated, countdown=2)
    if not zkb.is_covered(fight):
        queue_check(fight)
    missing_since = fight.summary.get("lookups_missing_since")
    if missing_since is not None:
        waited = int(timezone.now().timestamp()) - missing_since
        if waited < LOOKUP_GIVE_UP:
            wait = min(max(waited, LOOKUP_WAIT[0]), LOOKUP_WAIT[1])
            retry_lookups.apply_async(args=[fight.pk], countdown=wait, priority=6)


@shared_task(base=QueueOnce, once={"graceful": True})
def retry_lookups(fight_id: int) -> None:
    """Rebuild a fight whose last rebuild got no answer from ESI for some pilots, corporations or alliances.

    A task of its own: a rebuild that waits this long would keep the rebuilds for new uploads out of the queue.
    """
    from fightlog.services.fights import bump_versions, queue_rebuilds

    fights = Fight.objects.filter(pk=fight_id, deleted_at=None, summary__has_key="lookups_missing_since")
    if fights.exists():
        retry_conflicts(bump_versions, [fight_id])
        queue_rebuilds([fight_id], countdown=2)


@shared_task(
    bind=True,
    base=QueueOnce,
    once={"keys": ["fight_id"], "graceful": True, "unlock_before_run": True},
    max_retries=None,
)
def rebuild_fight(self, fight_id: int, failures: int = 0) -> None:
    """Rebuild one fight. Uploads that land during a run queue exactly one follow-up.

    ``failures``: how many runs before this one ended with a passing error. Celery's own count also
    has the waits for the lock, of which there can be any number.
    """
    try:
        _rebuild(fight_id)
    except LockBusy as ex:  # this fight is being rebuilt
        raise self.retry(countdown=10) from ex
    except PASSING_ERRORS as ex:
        if failures >= len(RETRY_DELAYS):
            raise  # the daily task has another go
        raise self.retry(args=[fight_id, failures + 1], countdown=RETRY_DELAYS[failures], exc=ex)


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


def _next_try(ex: Exception) -> int | None:
    """How many seconds after this error zKillboard is worth asking again. None when asking again won't help."""
    from fightlog.services import zkb

    if isinstance(ex, LockBusy):  # this fight is being checked, or too many others wait for zKillboard
        return 60
    if isinstance(ex, zkb.ZkbRateLimited):
        return _seconds_until(ex.retry_at)
    return 300 if isinstance(ex, requests.RequestException) else None


def _queue_recheck(fight: Fight, recheck: int) -> None:
    """Queue the first recheck after this one that is still ahead."""
    now = timezone.now()
    for step, delay in enumerate(RECHECKS[recheck:], start=recheck + 1):
        if fight.end_at + delay > now:
            link_zkill.apply_async(args=[fight.pk, step], eta=fight.end_at + delay, priority=6)
            break


@shared_task(bind=True, base=QueueOnce, once={"keys": ["fight_id", "recheck"], "graceful": True}, max_retries=5)
def link_zkill(self, fight_id: int, recheck: int = 0) -> None:
    if not app_settings.FIGHTLOG_ZKB_ENABLED:
        return
    fight = Fight.objects.filter(pk=fight_id).first()
    if fight is None or fight.is_deleted:
        return  # restoring a deleted fight queues this check again
    try:
        _check_kills(fight, recheck)
    except Exception as ex:
        wait = _next_try(ex)
        if wait and self.request.retries < self.max_retries:
            raise self.retry(countdown=wait, exc=ex)
        _queue_recheck(fight, recheck)  # zKillboard may be back by then
        raise
    _queue_recheck(fight, recheck)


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


def _queue_left_behind() -> None:
    """Queue what a task that failed or got lost with its worker has left undone.

    Whatever still has its task in the queue is not queued twice. After an outage this can be a lot,
    so every other task goes first.
    """
    from fightlog.services.fights import bump_versions, queue_rebuilds
    from fightlog.services.ingest import stuck_logs

    for log_id in stuck_logs().values_list("pk", flat=True):
        process_log.apply_async(args=[log_id], priority=8)
    unanswered = Fight.objects.filter(deleted_at=None, summary__has_key="lookups_missing_since")
    retry_conflicts(bump_versions, list(unanswered.values_list("pk", flat=True)))
    behind = Fight.objects.filter(built_version__lt=F("data_version"))
    # No countdown: a worker takes a task that waits for its time out of the queue, and then its priority is gone.
    queue_rebuilds(behind.values_list("pk", flat=True), countdown=0, priority=8)
    link_old_fights.apply_async(priority=8)  # checks that failed too often, or whose turn was lost


@shared_task(base=QueueOnce)
def purge_expired_logs() -> int:
    """Daily: delete no-PvP logs past their retention, and deleted fights past theirs. Returns logs deleted.

    Also has another go at everything that was left undone.
    """
    from fightlog.services.deletion import purge_expired_fights

    _queue_left_behind()
    _, per_model = CombatLog.objects.filter(status=CombatLog.Status.NO_PVP, purge_after__lt=timezone.now()).delete()
    return per_model.get("fightlog.CombatLog", 0) + purge_expired_fights().logs_deleted
