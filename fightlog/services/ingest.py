"""Upload validation and log processing (technical plan §4.1)."""

import gzip
import hashlib
from bisect import bisect_left
from dataclasses import dataclass
from datetime import datetime, timedelta
from datetime import timezone as dt_timezone
from itertools import pairwise

from django.db import IntegrityError, transaction
from django.utils import timezone

from allianceauth.services.hooks import get_extension_logger

from fightlog import app_settings
from fightlog.analysis.engagements import build_store, engagements_for_log, pilot_keys, pvp_rows, trim
from fightlog.analysis.store import BlobTooLarge, EventStore
from fightlog.catalog import load_catalog
from fightlog.locks import cache_lock
from fightlog.models import CombatLog, CombatLogUpload, Engagement, Fight
from fightlog.parser import PARSER_VERSION, UNREADABLE_LABELS, ParsedLog, parse_filename, parse_log, read_header
from fightlog.parser.reader import decode

logger = get_extension_logger(__name__)

# After this long a log that is still waiting or being parsed has probably lost its task. celery-once
# keeps a second task for a log out of the queue for as long.
STUCK_AFTER = timedelta(hours=1)
FAILED_MESSAGE = (
    "Something went wrong on the server. Upload the log again to give it another try. "
    "If it keeps failing, tell an admin."
)
TOO_BIG_MESSAGE = "A fight in this log is too big to store. An admin can raise the limit."

# The only log columns processing writes. Parsing takes a while, so saving every column would undo
# a purge's trimming or a longer copy that came in meanwhile.
PROCESSED_FIELDS = [
    "listener_name",
    "first_event_at",
    "last_event_at",
    "status",
    "status_message",
    "purge_after",
    "parser_version",
    "combat_lines",
    "matched_lines",
    "warnings",
    "context",
    "label_template",
]


@dataclass
class UploadResult:
    status: str  # accepted, duplicate, replaced, unchanged, requeued, rejected
    message: str
    log: CombatLog | None = None

    @property
    def ok(self) -> bool:
        return self.status != "rejected"


def _dt(epoch: int | None) -> datetime | None:
    return datetime.fromtimestamp(epoch, tz=dt_timezone.utc) if epoch is not None else None


def _owned_character_ids(user) -> set[int]:
    return set(user.character_ownerships.values_list("character__character_id", flat=True))


def _listener_id(user, listener_name: str, filename_id: int | None) -> int | None:
    if filename_id:
        return filename_id
    match = user.character_ownerships.filter(character__character_name=listener_name).first()
    if match:
        return match.character.character_id
    from fightlog.services.resolve import resolve_names

    rn = resolve_names([listener_name]).get(listener_name)
    return rn.character_id if rn else None


def accept_upload(user, filename: str, data: bytes) -> UploadResult:
    try:
        return _accept(user, filename, data)
    except IntegrityError:
        # The same log came in twice at once, and the other copy was stored first. Now it is found.
        return _accept(user, filename, data)


def _accept(user, filename: str, data: bytes) -> UploadResult:
    if len(data) > app_settings.FIGHTLOG_MAX_UPLOAD_MB * 1024 * 1024:
        return UploadResult("rejected", f"File is larger than {app_settings.FIGHTLOG_MAX_UPLOAD_MB} MB.")
    listener_name, session = read_header(decode(data[:4096]))
    if not listener_name:
        return UploadResult("rejected", "Not a gamelog with a listener (empty character-select session?).")
    filename_session, filename_id = parse_filename(filename)
    session = session or filename_session
    character_id = _listener_id(user, listener_name, filename_id)
    owned = character_id in _owned_character_ids(user) if character_id else False
    if not owned and not user.has_perm("fightlog.upload_any_log"):
        return UploadResult("rejected", f"Listener {listener_name} is not one of your characters.")
    sha = hashlib.sha256(data).hexdigest()
    existing = CombatLog.objects.filter(sha256=sha).first()
    if existing:
        _, created = CombatLogUpload.objects.get_or_create(
            log=existing, user=user, defaults={"original_filename": filename[:255]}
        )
        message = "Already uploaded; credited to you too." if created else "You already uploaded this log."
        return _requeued(existing, message) or UploadResult("duplicate", message, existing)
    session_dt = _dt(session)
    same = (
        CombatLog.objects.filter(listener_character_id=character_id, session_started_at=session_dt).first()
        if character_id and session_dt
        else None
    )
    if same:
        stored = same.raw_bytes()
        if data.startswith(stored):
            with transaction.atomic():
                # Its engagements stay until process_log swaps them: they say which fights it is in.
                same.raw_gz = gzip.compress(data)
                same.raw_size = len(data)
                same.sha256 = sha
                same.status = CombatLog.Status.PENDING
                same.status_message = ""
                same.save(update_fields=["raw_gz", "raw_size", "sha256", "status", "status_message"])
                CombatLogUpload.objects.get_or_create(
                    log=same, user=user, defaults={"original_filename": filename[:255]}
                )
                _enqueue_processing(same)
            return UploadResult("replaced", "Replaced the shorter copy of this session.", same)
        if stored.startswith(data):
            CombatLogUpload.objects.get_or_create(log=same, user=user, defaults={"original_filename": filename[:255]})
            message = "A longer copy of this session is already stored."
            return _requeued(same, message) or UploadResult("unchanged", message, same)
        return UploadResult("rejected", "A different log for the same session is already stored.")
    raw_gz = gzip.compress(data)
    with transaction.atomic():
        log = CombatLog.objects.create(
            listener_character_id=character_id,
            listener_name=listener_name[:100],
            session_started_at=session_dt,
            sha256=sha,
            raw_gz=raw_gz,
            raw_size=len(data),
        )
        CombatLogUpload.objects.create(log=log, user=user, original_filename=filename[:255])
        _enqueue_processing(log)
    return UploadResult("accepted", "Queued for processing.", log)


def _enqueue_processing(log: CombatLog) -> None:
    from fightlog import tasks

    transaction.on_commit(lambda: tasks.process_log.apply_async(args=[log.pk], priority=4))


def stuck_logs():
    """The logs that have been waiting or being parsed for so long that their task is probably lost.

    A log can also be here because it is parsed again long after its upload, as nothing records when
    that began. Queueing it then does no harm: its task is in the queue or running, so there won't be a second.
    """
    unfinished = [CombatLog.Status.PENDING, CombatLog.Status.PARSING]
    return CombatLog.objects.filter(status__in=unfinished, created_at__lt=timezone.now() - STUCK_AFTER)


def _requeued(log: CombatLog, message: str) -> UploadResult | None:
    """Queue a stored log again that was uploaded once more, if it failed or got stuck. None when it needs nothing."""
    failed = CombatLog.objects.filter(pk=log.pk, status=CombatLog.Status.FAILED)
    with transaction.atomic():
        if failed.update(status=CombatLog.Status.PENDING, status_message=""):
            reason = "Processing it had failed, so it is back in the queue."
        elif stuck_logs().filter(pk=log.pk).exists():
            reason = "Processing it never finished, so it is back in the queue."
        else:
            return None
        _enqueue_processing(log)
    return UploadResult("requeued", f"{message} {reason}", log)


def mark_failed(log_id: int) -> CombatLog | None:
    """Give up on processing a log. Returns it, or None when it is gone by now."""
    state = {"status": CombatLog.Status.FAILED, "status_message": FAILED_MESSAGE}
    if not CombatLog.objects.filter(pk=log_id).update(**state):
        return None
    return CombatLog.objects.defer("raw_gz").filter(pk=log_id).first()


def detach_log(log: CombatLog) -> set[int]:
    """Remove a log's engagements; returns the fights that need a rebuild."""
    fight_ids = set(log.engagements.exclude(fight__isnull=True).values_list("fight_id", flat=True))
    log.engagements.all().delete()
    from fightlog.services.fights import bump_versions

    bump_versions(fight_ids)
    return fight_ids


def process_log(log: CombatLog) -> set[int]:
    """Parse a log into engagements and assign them to fights. Returns affected fight IDs."""
    if not CombatLog.objects.filter(pk=log.pk).update(status=CombatLog.Status.PARSING):
        return set()  # deleted before its turn came
    parsed = parse_log(log.raw_bytes(), load_catalog())
    log.parser_version = PARSER_VERSION
    log.combat_lines = parsed.combat_lines
    log.matched_lines = parsed.matched_lines
    log.warnings = dict(parsed.warnings.most_common(50))
    if UNREADABLE_LABELS in parsed.warnings:  # the uploader can do something about this one
        log.warnings[UNREADABLE_LABELS] = parsed.warnings[UNREADABLE_LABELS]
    log.context = [c.to_dict() for c in parsed.context]
    log.label_template = parsed.label_template
    log.first_event_at = _dt(parsed.first_event_t)
    log.last_event_at = _dt(parsed.last_event_t)
    if parsed.listener:
        log.listener_name = parsed.listener[:100]
    # Swap the engagements in one step under the clustering lock, which a purge holds too. A log is
    # then never seen outside its fights, so a purge can't miss it.
    with cache_lock("clustering", timeout=300), transaction.atomic():
        current = CombatLog.objects.select_for_update().defer("raw_gz").filter(pk=log.pk).first()
        if current is None:
            return set()  # deleted or purged while it was parsed
        if current.sha256 == log.sha256:
            log.purged_ranges = current.purged_ranges
            return _store_parsed(log, parsed, current.last_event_at)
        log.refresh_from_db()
    # A longer copy came in while the shorter one was parsed, and its own task may have been dropped.
    return process_log(log)


def _cut(store: EventStore, starts: list[datetime], log: CombatLog, parsed: ParsedLog) -> list[EventStore]:
    """A store in one piece per start, up to the next one. A piece only knows its own pilots and hulls.

    What comes before the first start belongs to the first piece.
    """
    if len(starts) == 1:
        return [store]
    events = {event.line_no: event for event in parsed.events}
    times = store.column("t")
    edges = [0, *(bisect_left(times, int(start.timestamp())) for start in starts[1:]), len(times)]
    pieces = [trim(store.slice(lo, hi)).column("line_no") for lo, hi in pairwise(edges)]
    return [build_store([events[n] for n in lines], log.pk, parsed.listener) for lines in pieces]


def _store_parsed(log: CombatLog, parsed: ParsedLog, seen_until: datetime | None = None) -> set[int]:
    """Replace a log's engagements with freshly parsed ones. The caller holds the clustering lock.

    ``seen_until``: the last event the log had until now. What comes later is from a longer copy.
    """
    from fightlog.services.clustering import assign_log_engagements, homes_before

    # A split, move or merge by hand doesn't hold the clustering lock: wait for one that is being saved.
    previous = list(log.engagements.select_for_update().exclude(fight__isnull=True).defer("store"))
    affected = detach_log(log)
    if not parsed.is_english:
        log.status = CombatLog.Status.REJECTED
        log.status_message = "This log isn't in English. Set the client language to English to upload logs."
        log.save(update_fields=PROCESSED_FIELDS)
        return affected
    stores = engagements_for_log(
        parsed,
        log.pk,
        app_settings.FIGHTLOG_ENGAGEMENT_GAP_SECONDS,
        app_settings.FIGHTLOG_MIN_PVP_EVENTS,
        skip_ranges=log.purged_ranges or (),  # fights deleted for good don't come back
        known=[(int(e.start_at.timestamp()), int(e.end_at.timestamp())) for e in previous],
        seen_until=int(seen_until.timestamp()) if seen_until else None,
    )
    if not stores:
        log.status = CombatLog.Status.NO_PVP
        log.status_message = "No PvP found."
        log.purge_after = timezone.now() + timedelta(days=app_settings.FIGHTLOG_NO_PVP_RETENTION_DAYS)
        log.save(update_fields=PROCESSED_FIELDS)
        return affected
    homes = {}
    try:
        for whole in stores:
            before = homes_before(_dt(whole.column("t")[0]), _dt(whole.column("t")[-1]), previous, pilot_keys(whole))
            for home, store in zip(before, _cut(whole, [home.start_at for home in before], log, parsed)):
                if not store:
                    continue  # nothing is left of this part
                engagement = Engagement.objects.create(
                    log=log,
                    start_at=_dt(store.column("t")[0]),
                    end_at=_dt(store.column("t")[-1]),
                    event_count=len(pvp_rows(store)),
                    actor_keys=pilot_keys(store),
                    store=store.encode(app_settings.FIGHTLOG_MAX_BLOB_BYTES),
                )
                homes[engagement.pk] = home
    except BlobTooLarge as ex:
        logger.error("Log %s needs a larger FIGHTLOG_MAX_BLOB_BYTES: %s", log.pk, ex)
        log.engagements.all().delete()
        log.status = CombatLog.Status.FAILED
        log.status_message = TOO_BIG_MESSAGE
        log.save(update_fields=PROCESSED_FIELDS)
        return affected
    log.status = CombatLog.Status.PARSED
    log.status_message = ""
    log.purge_after = None
    log.save(update_fields=PROCESSED_FIELDS)
    affected |= assign_log_engagements(log, homes)
    return affected


def fight_ids_for_log(log: CombatLog) -> list[int]:
    return list(Fight.objects.filter(engagements__log=log).distinct().values_list("pk", flat=True))
