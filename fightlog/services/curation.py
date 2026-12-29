"""Curation actions with history (technical plan §4.4 and §8)."""

from dataclasses import dataclass, field
from datetime import datetime, timedelta
from datetime import timezone as dt_timezone

from django.db import transaction
from django.db.models import Count, Q
from django.utils import timezone

from fightlog import app_settings
from fightlog.analysis.attribution import parse_ship_only_key
from fightlog.analysis.engagements import cut_store, pilot_keys, pvp_rows
from fightlog.analysis.sides import GROUP_PREFIX, make_party
from fightlog.analysis.store import EventStore
from fightlog.models import (
    AttributionOverride,
    CombatLog,
    DiscordPost,
    DiscordWebhook,
    Engagement,
    Fight,
    FightChange,
    FightKillmail,
    FightRedirect,
    LogExclusion,
    Participant,
    Side,
    SideOverride,
    Tag,
)

from .fights import bump_versions, editable_fights, queue_rebuilds, record_change
from .rebuild import friendly_groups

# The only fight columns a merge writes to the survivor: a delete made meanwhile must stand.
MERGED_FIELDS = [
    "title",
    "title_is_manual",
    "notes",
    "system",
    "system_source",
    "start_at",
    "end_at",
    "is_curated",
    "updated_at",
]
NEARBY = timedelta(hours=6)  # how far away a fight may be to be offered for a merge or a move
MAX_NEARBY = 20
MAX_APART = timedelta(hours=24)  # the timeline has a point for every few seconds from the first event to the last


def _lock(model, *pks: int) -> set[int]:
    """Keep others from changing these rows until this transaction ends. Returns the IDs of those that still exist.

    A new row that points to a fight or a log locks it too in MariaDB, but only so that nobody deletes it. Two edits
    can both hold such a lock on a fight. When they then change the fight, each waits for the other, and one fails.
    So an edit locks what it changes before it writes anything, in the order that process_log does: first logs, then
    engagements, then fights.
    """
    return set(model.objects.select_for_update().filter(pk__in=pks).order_by("pk").values_list("pk", flat=True))


def _lock_or_fail(model, *pks: int) -> None:
    """Like _lock, for an edit that makes no sense any more when one of them is gone. The view answers 404 then."""
    if len(_lock(model, *pks)) < len(set(pks)):
        raise model.DoesNotExist(f"{model.__name__} deleted or merged in the meantime")


def _side_for_order(fight: Fight, order: int, name: str | None = None) -> Side:
    side = fight.sides.filter(order=order).first()
    if side is None:
        default = "Friendly" if order == 0 else ("Hostile" if order == 1 else f"Hostile {order}")
        side = Side.objects.create(fight=fight, order=order, is_friendly=order == 0, name=name or default)
    return side


def _apart(fight: Fight, other: Fight) -> timedelta:
    """The time between two fights, zero if they overlap."""
    return max(other.start_at - fight.end_at, fight.start_at - other.end_at, timedelta())


def _halves(fight: Fight) -> set[int]:
    """The fights that a split has cut this one off from. The user may want to undo that."""
    splits = fight.changes.filter(action=FightChange.Action.SPLIT).values_list("details", flat=True)
    halves = {details.get("new_fight") or details.get("from_fight") for details in splits}
    return halves | set(FightRedirect.objects.filter(old_id__in=halves).values_list("fight", flat=True))


def is_too_far(fight: Fight, other: Fight) -> bool:
    """Whether two fights are too far apart to be merged, or for a log to move from one to the other."""
    return _apart(fight, other) > MAX_APART and other.pk not in _halves(fight)


def nearby_fights(fight: Fight, user) -> list[Fight]:
    """The fights this one can be merged with, or a log of it moved to: those nearby, the nearest first, and always
    the other halves of a split."""
    halves = _halves(fight)
    near = Q(start_at__lte=fight.end_at + NEARBY, end_at__gte=fight.start_at - NEARBY)
    fights = editable_fights(user).exclude(pk=fight.pk).filter(near | Q(pk__in=halves))

    def distance(other: Fight) -> tuple:
        return _apart(fight, other), abs(other.start_at - fight.start_at), other.pk

    found = sorted(fights.only("title", "start_at", "end_at"), key=distance)
    return [other for n, other in enumerate(found) if n < MAX_NEARBY or other.pk in halves]


def merge_fights(fights: list[Fight], user=None) -> Fight:
    """Merge into one fight: the curated one, else the one with most logs, else the oldest."""
    ids = {f.pk for f in fights}
    absorbed = []
    with transaction.atomic():
        _lock(Engagement, *Engagement.objects.filter(fight__in=ids).values_list("pk", flat=True))
        fights = list(Fight.objects.select_for_update().filter(pk__in=ids).order_by("pk"))
        if not fights:
            raise Fight.DoesNotExist("All of them were deleted or merged in the meantime")
        counts = dict(
            Fight.objects.filter(pk__in=ids).annotate(n=Count("engagements__log", distinct=True)).values_list("pk", "n")
        )
        survivor = sorted(fights, key=lambda f: (not f.is_curated, -counts.get(f.pk, 0), f.pk))[0]
        if len(fights) == 1 < len(ids):
            return survivor  # somebody else has just merged them
        for other in fights:
            if other.pk == survivor.pk:
                continue
            for fight in (survivor, other):
                # A log that has left the fight since it was excluded there may count in the one it comes from now.
                fight.log_exclusions.exclude(log__in=fight.engagements.values("log")).delete()
            taken = set(survivor.log_exclusions.values_list("log_id", flat=True))
            for exclusion in other.log_exclusions.exclude(log__in=taken):
                exclusion.fight = survivor
                exclusion.save(update_fields=["fight"])
            Engagement.objects.filter(fight=other).update(fight=survivor)
            if other.title_is_manual and not survivor.title_is_manual:
                survivor.title, survivor.title_is_manual = other.title, True
            if other.notes:
                survivor.notes = (survivor.notes + "\n\n" if survivor.notes else "") + (
                    f"— merged from fight #{other.pk} —\n{other.notes}"
                )
            survivor.tags.add(*other.tags.all())
            by_hand = (survivor.system_source == "manual", other.system_source == "manual")
            if other.system_id and (not survivor.system_id or by_hand == (False, True)):
                survivor.system_id, survivor.system_source = other.system_id, other.system_source
            survivor.start_at = min(survivor.start_at, other.start_at)
            survivor.end_at = max(survivor.end_at, other.end_at)
            survivor.is_curated = survivor.is_curated or other.is_curated
            FightChange.objects.filter(fight=other).update(fight=survivor)
            DiscordPost.objects.filter(fight=other).update(fight=survivor)
            taken = set(survivor.side_overrides.values_list("participant_key", flat=True))
            for override in SideOverride.objects.filter(fight=other).select_related("side"):
                if override.participant_key not in taken:
                    target = (
                        _side_for_order(survivor, override.side.order, override.side.name) if override.side else None
                    )
                    SideOverride.objects.create(
                        fight=survivor, participant_key=override.participant_key, side=target, user=override.user
                    )
            taken = set(survivor.attribution_overrides.values_list("log_id", "polarity", "raw_label"))
            for override in AttributionOverride.objects.filter(fight=other):
                if (override.log_id, override.polarity, override.raw_label) not in taken:
                    override.fight = survivor
                    override.save(update_fields=["fight"])
            existing = set(survivor.fight_killmails.values_list("killmail_id", flat=True))
            for link in FightKillmail.objects.filter(fight=other):
                if link.killmail_id not in existing:
                    FightKillmail.objects.create(fight=survivor, killmail_id=link.killmail_id, role=link.role)
            FightRedirect.objects.filter(fight=other).update(fight=survivor)
            FightRedirect.objects.update_or_create(old_id=other.pk, defaults={"fight": survivor})
            absorbed.append(other.pk)
            other.delete()
        survivor.save(update_fields=MERGED_FIELDS)
        record_change(survivor, user, FightChange.Action.MERGE, absorbed=absorbed)
        bump_versions([survivor.pk])
    queue_rebuilds([survivor.pk], countdown=2)
    return survivor


def _epoch(dt: datetime) -> int:
    return int(dt.timestamp())


def split_fight(fight: Fight, at: datetime, user) -> Fight | None:
    """Engagements after ``at`` move to a new fight; engagements spanning it are cut in two.

    None when there is nothing after ``at``, for example because somebody else has just split the fight there.
    """
    cut = _epoch(at)
    with transaction.atomic():
        _lock(CombatLog, *fight.engagements.values_list("log", flat=True))
        _lock(Engagement, *fight.engagements.values_list("pk", flat=True))
        _lock_or_fail(Fight, fight.pk)
        if not fight.engagements.filter(end_at__gt=at).exists():
            return None
        new = Fight.objects.create(title=f"Fight {at:%Y-%m-%d %H:%M}", start_at=at, end_at=at, is_curated=True)
        for engagement in list(fight.engagements.all()):
            if engagement.start_at >= at:
                engagement.fight = new
                engagement.save(update_fields=["fight"])
            elif engagement.end_at > at:
                before, after = cut_store(EventStore.decode(engagement.store), cut)
                if len(after):
                    engagement.store = before.encode(app_settings.FIGHTLOG_MAX_BLOB_BYTES)
                    engagement.end_at = datetime.fromtimestamp(before.column("t")[-1], tz=dt_timezone.utc)
                    engagement.event_count = len(pvp_rows(before))
                    engagement.actor_keys = pilot_keys(before)
                    engagement.save()
                    Engagement.objects.create(
                        log=engagement.log,
                        fight=new,
                        start_at=datetime.fromtimestamp(after.column("t")[0], tz=dt_timezone.utc),
                        end_at=datetime.fromtimestamp(after.column("t")[-1], tz=dt_timezone.utc),
                        event_count=len(pvp_rows(after)),
                        actor_keys=pilot_keys(after),
                        store=after.encode(app_settings.FIGHTLOG_MAX_BLOB_BYTES),
                    )
        # Both halves start with every kill, and the rebuild of each drops those of the other.
        FightKillmail.objects.bulk_create(
            FightKillmail(fight=new, killmail_id=killmail_id, role=role)
            for killmail_id, role in fight.fight_killmails.values_list("killmail_id", "role")
        )
        LogExclusion.objects.bulk_create(
            LogExclusion(fight=new, log_id=e.log_id, reason=e.reason, user_id=e.user_id, at=e.at)
            for e in fight.log_exclusions.filter(log__in=new.engagements.values("log"))
        )
        for half in (fight, new):
            if not half.engagements.exists():  # no logs, so no time its kills could have happened in
                half.fight_killmails.all().delete()
        from .clustering import refresh_window

        refresh_window(fight)
        refresh_window(new)
        record_change(fight, user, FightChange.Action.SPLIT, at=at.isoformat(), new_fight=new.pk)
        record_change(new, user, FightChange.Action.SPLIT, at=at.isoformat(), from_fight=fight.pk)
        Fight.objects.filter(pk__in=[fight.pk, new.pk]).update(is_curated=True)
        bump_versions([fight.pk, new.pk])
    queue_rebuilds([fight.pk, new.pk], countdown=2)
    return new


def move_engagement(engagement: Engagement, target: Fight, user) -> None:
    source = engagement.fight
    with transaction.atomic():
        _lock_or_fail(Engagement, engagement.pk)
        _lock_or_fail(Fight, *(f.pk for f in (source, target) if f))
        engagement.fight = target
        engagement.save(update_fields=["fight"])
        from .clustering import refresh_window

        for fight in (source, target):
            if fight:
                refresh_window(fight)
                record_change(
                    fight,
                    user,
                    FightChange.Action.MOVE,
                    engagement=engagement.pk,
                    source=source.pk if source else None,
                    target=target.pk,
                )
        bump_versions([f.pk for f in (source, target) if f])
    queue_rebuilds([f.pk for f in (source, target) if f], countdown=2)


def rename(fight: Fight, title: str, user) -> None:
    with transaction.atomic():
        _lock_or_fail(Fight, fight.pk)
        fight.title, fight.title_is_manual = title[:200], True
        fight.save(update_fields=["title", "title_is_manual"])
        record_change(fight, user, FightChange.Action.RENAME, title=fight.title)


def set_notes(fight: Fight, notes: str, user) -> None:
    with transaction.atomic():
        _lock_or_fail(Fight, fight.pk)
        fight.notes = notes
        fight.save(update_fields=["notes"])
        record_change(fight, user, FightChange.Action.NOTES)


def set_tags(fight: Fight, tags: list[str], user) -> None:
    clean = sorted({t.strip().lstrip("#")[:50] for t in tags if t.strip().lstrip("#")})
    # Before the transaction: every fight can use a tag, so nobody should have to wait for a new one.
    chosen = [Tag.objects.get_or_create(name=t)[0] for t in clean]
    with transaction.atomic():
        _lock_or_fail(Fight, fight.pk)
        fight.tags.set(chosen)
        record_change(fight, user, FightChange.Action.TAGS, tags=clean)


def set_system(fight: Fight, system_name: str, user) -> bool:
    from .resolve import solar_system_by_name

    system = solar_system_by_name(system_name)
    if system is None:
        return False
    with transaction.atomic():
        _lock_or_fail(Fight, fight.pk)
        fight.system, fight.system_source = system, Fight.SystemSource.MANUAL
        fight.save(update_fields=["system", "system_source"])
        record_change(fight, user, FightChange.Action.SYSTEM, system=system.name)
    return True


def reset_system(fight: Fight, user) -> bool:
    """Have the next rebuild find the system by itself again. False when nobody had set it."""
    with transaction.atomic():
        _lock_or_fail(Fight, fight.pk)
        by_hand = Fight.objects.filter(pk=fight.pk, system_source=Fight.SystemSource.MANUAL)
        if not by_hand.update(system=None, system_source=Fight.SystemSource.NONE):
            return False
        record_change(fight, user, FightChange.Action.SYSTEM, system="automatic")
        bump_versions([fight.pk])
    queue_rebuilds([fight.pk], countdown=1)
    return True


@dataclass
class SideGroup:
    """Pilots who are placed on a side together: an alliance, else a corporation."""

    key: str  # what a move of the whole group is stored under
    pilots: list[Participant] = field(default_factory=list)
    other_keys: set[str] = field(default_factory=set)  # its other names, and those of its corporations

    @property
    def label(self) -> str:
        pilot, kind = self.pilots[0], self.key.split(":")[1]
        ticker = pilot.alliance_ticker if kind in ("a", "at") else pilot.corporation_ticker
        count = len(self.pilots)
        return f"{ticker or self.key.split(':', 2)[2]} ({count} pilot{'' if count == 1 else 's'})"

    @property
    def side_names(self) -> str:
        return ", ".join(sorted({pilot.side.name if pilot.side else "Unknown" for pilot in self.pilots}))

    @property
    def is_moved(self) -> bool:
        return all(pilot.side_source == "manual" for pilot in self.pilots)


def side_groups(fight: Fight) -> dict[str, SideGroup]:
    """The groups the next rebuild will find in this fight, by key. A pilot without a corporation is no group."""
    allies = friendly_groups()
    groups: dict[str, SideGroup] = {}
    for p in fight.participants.filter(kind=Participant.Kind.PILOT).select_related("side").order_by("name"):
        party = make_party(p.key, p.corporation_id, p.corporation_ticker, p.alliance_id, p.alliance_ticker, allies)
        if party.group.startswith("i:"):
            continue
        key, *other_keys = [GROUP_PREFIX + name for name in party.names]
        group = groups.setdefault(key, SideGroup(key))
        group.pilots.append(p)
        group.other_keys.update(other_keys)
    for group in groups.values():
        group.other_keys -= set(groups)
    return groups


def _forget_moves(fight: Fight, keys: list[str], groups: dict[str, SideGroup]) -> int:
    """Delete the stored moves of these pilots and groups. A group takes those of its own pilots along."""
    forget = set(keys)
    for group in (groups[key] for key in keys if key in groups):
        forget |= {pilot.key for pilot in group.pilots} | group.other_keys
    return SideOverride.objects.filter(fight=fight, participant_key__in=forget).delete()[0]


def _moved(keys: list[str], groups: dict[str, SideGroup]) -> list[str]:
    """Who was moved, as the history names them."""
    return [groups[key].label if key in groups else key.removeprefix("p:") for key in keys]


def set_side(fight: Fight, keys: list[str], side: Side | None, user) -> None:
    """Move pilots, or whole groups by their key, to a side (None = Unknown). The latest choice for a pilot counts:
    moving a group replaces earlier moves of its pilots, and one of them can still be moved elsewhere afterwards."""
    with transaction.atomic():
        _lock_or_fail(Fight, fight.pk)  # also so that no move of a pilot comes in between while his group is moved
        groups = side_groups(fight)
        chosen = [key for key in keys if key in groups]
        _forget_moves(fight, chosen, groups)
        covered = {pilot.key for key in chosen for pilot in groups[key].pilots}
        stored = [key for key in keys if key not in covered]
        # Under all its names: ESI may put one of its corporations into another alliance by the next rebuild.
        stored += sorted({name for key in chosen for name in groups[key].other_keys})
        for key in stored:
            SideOverride.objects.update_or_create(
                fight=fight, participant_key=key, defaults={"side": side, "user": user}
            )
        name = side.name if side else "Unknown"
        record_change(fight, user, FightChange.Action.SIDE, moved=_moved(keys, groups), side=name)
        bump_versions([fight.pk])
    queue_rebuilds([fight.pk], countdown=1)


def reset_side(fight: Fight, keys: list[str], user) -> bool:
    """Undo moves, so that these pilots and groups are guessed again. False when none of them was moved."""
    with transaction.atomic():
        _lock_or_fail(Fight, fight.pk)
        groups = side_groups(fight)
        # A pilot's own move to where his group was moved too, as the upgrade leaves it, goes back with the group's.
        moves = dict(SideOverride.objects.filter(fight=fight).values_list("participant_key", "side"))
        for key in (moves.keys() & groups) - set(keys):
            bound = {pilot.key for pilot in groups[key].pilots if (pilot.key, moves[key]) in moves.items()}
            keys = [key for key in keys if key not in bound]
        if not _forget_moves(fight, keys, groups):
            return False
        record_change(fight, user, FightChange.Action.SIDE, moved=_moved(keys, groups), side="guessed again")
        bump_versions([fight.pk])
    queue_rebuilds([fight.pk], countdown=1)
    return True


def rename_side(side: Side, name: str, user) -> None:
    with transaction.atomic():
        _lock_or_fail(Fight, side.fight_id)  # a side only goes with its fight
        side.name, side.name_is_manual = name[:100], True
        side.save(update_fields=["name", "name_is_manual"])
        record_change(side.fight, user, FightChange.Action.SIDE_RENAME, side=side.pk, name=side.name)


def attribute(fight: Fight, actor_key: str, pilot_key: str, user) -> bool:
    parsed = parse_ship_only_key(actor_key)
    if not parsed:
        return False
    log_id, polarity, label = parsed
    with transaction.atomic():
        if not _lock(CombatLog, log_id):
            return False
        _lock_or_fail(Fight, fight.pk)
        AttributionOverride.objects.update_or_create(
            fight=fight,
            log_id=log_id,
            polarity=polarity,
            raw_label=label,
            defaults={"participant_key": pilot_key, "user": user},
        )
        record_change(fight, user, FightChange.Action.ATTRIBUTE, actor=actor_key, pilot=pilot_key)
        bump_versions([fight.pk])
    queue_rebuilds([fight.pk], countdown=1)
    return True


def reset_attribution(fight: Fight, actor_key: str, user) -> bool:
    """Forget which pilot a curator chose for an actor. False when there is no such choice."""
    parsed = parse_ship_only_key(actor_key)
    if not parsed:
        return False
    log_id, polarity, label = parsed
    with transaction.atomic():
        _lock_or_fail(Fight, fight.pk)
        chosen = AttributionOverride.objects.filter(fight=fight, log_id=log_id, polarity=polarity, raw_label=label)
        if not chosen.delete()[0]:
            return False
        record_change(fight, user, FightChange.Action.ATTRIBUTE, actor=actor_key, pilot="automatic")
        bump_versions([fight.pk])
    queue_rebuilds([fight.pk], countdown=1)
    return True


def set_excluded(fight: Fight, log: CombatLog, excluded: bool, reason: str, user) -> None:
    """Leave a log out of this fight's numbers for everyone, or count it again. Its other fights don't change."""
    reason = reason[:255] if excluded else ""
    action = FightChange.Action.EXCLUDE if excluded else FightChange.Action.INCLUDE
    with transaction.atomic():
        _lock_or_fail(CombatLog, log.pk)
        _lock_or_fail(Fight, fight.pk)
        if excluded:
            LogExclusion.objects.update_or_create(
                fight=fight, log=log, defaults={"reason": reason, "user": user, "at": timezone.now()}
            )
        else:
            LogExclusion.objects.filter(fight=fight, log=log).delete()
            # A check made without the log looked at a shorter fight: have the rebuild ask for another.
            Fight.objects.filter(pk=fight.pk).update(zkb_coverage="")
        record_change(fight, user, action, log=log.pk, listener=log.listener_name, reason=reason)
        bump_versions([fight.pk])
    queue_rebuilds([fight.pk], countdown=1)


def add_discord_post(fight: Fight, webhook: DiscordWebhook, user) -> DiscordPost:
    """A post for the task to send."""
    with transaction.atomic():
        _lock_or_fail(Fight, fight.pk)
        post = DiscordPost.objects.create(fight=fight, webhook=webhook, user=user)
        record_change(fight, user, FightChange.Action.DISCORD, curates=False, webhook=webhook.name)
    return post


def can_delete_log(user, log: CombatLog) -> bool:
    if user.has_perm("fightlog.curate_fights"):
        return True
    if log.uploads.filter(user=user).exists():
        return True
    return (
        bool(log.listener_character_id)
        and user.character_ownerships.filter(character__character_id=log.listener_character_id).exists()
    )


def delete_log(log: CombatLog, user) -> list[int]:
    with transaction.atomic():
        if not _lock(CombatLog, log.pk):
            return []  # somebody else has just deleted it
        engagements = log.engagements.select_for_update().exclude(fight__isnull=True)
        fight_ids = sorted(set(engagements.values_list("fight_id", flat=True)))
        _lock(Fight, *fight_ids)
        for fight in Fight.objects.filter(pk__in=fight_ids):
            record_change(
                fight, user, FightChange.Action.DELETE_LOG, curates=False, log=log.pk, listener=log.listener_name
            )
        log.delete()
        bump_versions(fight_ids)
    queue_rebuilds(fight_ids, countdown=1)
    return fight_ids
