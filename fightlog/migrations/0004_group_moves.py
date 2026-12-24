"""Until now a move of one pilot took his whole group along. Now it moves him alone, so keep what the page showed."""

from django.db import migrations

# How a group is named, see Party.names: the first one a pilot has is his group.
NAMES = (("a", "alliance_id"), ("at", "alliance_ticker"), ("c", "corporation_id"), ("ct", "corporation_ticker"))


def _names(pilot) -> list[str]:
    return [f"g:{kind}:{getattr(pilot, field)}" for kind, field in NAMES if getattr(pilot, field)]


def keep_moved_groups(apps, schema_editor):
    SideOverride = apps.get_model("fightlog", "SideOverride")
    Participant = apps.get_model("fightlog", "Participant")
    for move in SideOverride.objects.filter(participant_key__startswith="p:", side__isnull=False).order_by("pk"):
        pilots = {p.key: p for p in Participant.objects.filter(fight_id=move.fight_id, kind="pilot")}
        moved = pilots.get(move.participant_key)
        if moved is None or not _names(moved):
            continue
        group = [p for p in pilots.values() if _names(p)[:1] == _names(moved)[:1]]
        # Pilots with a move of their own, for example to Unknown, say nothing about where the group went.
        own = set(SideOverride.objects.filter(fight_id=move.fight_id).values_list("participant_key", flat=True))
        followers = [p for p in group if p.key not in own] or group
        if any(p.side_id != move.side_id for p in followers):
            continue  # the others are elsewhere, so this move was about him
        names = {name for p in group for name in _names(p)}
        others = {name for p in pilots.values() if p not in group for name in _names(p)}
        for name in sorted(names - others):
            SideOverride.objects.update_or_create(
                fight_id=move.fight_id,
                participant_key=name,
                defaults={"side_id": move.side_id, "user_id": move.user_id},
            )


class Migration(migrations.Migration):

    dependencies = [
        ("fightlog", "0003_fight_zkb_coverage"),
    ]

    operations = [
        migrations.RunPython(keep_moved_groups, migrations.RunPython.noop),
    ]
