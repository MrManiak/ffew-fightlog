"""An exclusion used to count in every fight the log was in. Now each fight has its own."""

import django.db.models.deletion
import django.utils.timezone
from django.conf import settings
from django.db import migrations, models


def keep_exclusions(apps, schema_editor):
    CombatLog = apps.get_model("fightlog", "CombatLog")
    LogExclusion = apps.get_model("fightlog", "LogExclusion")
    for log in CombatLog.objects.filter(excluded=True).defer("raw_gz"):
        fight_ids = log.engagements.exclude(fight__isnull=True).order_by().values_list("fight_id", flat=True).distinct()
        LogExclusion.objects.bulk_create(
            LogExclusion(
                fight_id=fight_id,
                log=log,
                reason=log.excluded_reason,
                user_id=log.excluded_by_id,
                at=log.excluded_at or django.utils.timezone.now(),
            )
            for fight_id in fight_ids
        )


def exclude_everywhere(apps, schema_editor):
    """Back to the older version, which only knows logs that are excluded from all their fights."""
    LogExclusion = apps.get_model("fightlog", "LogExclusion")
    for exclusion in LogExclusion.objects.select_related("log").order_by("at"):
        log = exclusion.log
        log.excluded, log.excluded_reason = True, exclusion.reason
        log.excluded_by_id, log.excluded_at = exclusion.user_id, exclusion.at
        log.save(update_fields=["excluded", "excluded_reason", "excluded_by", "excluded_at"])


class Migration(migrations.Migration):

    dependencies = [
        migrations.swappable_dependency(settings.AUTH_USER_MODEL),
        ("fightlog", "0004_group_moves"),
    ]

    operations = [
        migrations.CreateModel(
            name="LogExclusion",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("reason", models.CharField(blank=True, max_length=255)),
                ("at", models.DateTimeField(default=django.utils.timezone.now)),
                (
                    "fight",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.CASCADE, related_name="log_exclusions", to="fightlog.fight"
                    ),
                ),
                (
                    "log",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.CASCADE, related_name="exclusions", to="fightlog.combatlog"
                    ),
                ),
                (
                    "user",
                    models.ForeignKey(
                        blank=True,
                        null=True,
                        on_delete=django.db.models.deletion.SET_NULL,
                        related_name="+",
                        to=settings.AUTH_USER_MODEL,
                    ),
                ),
            ],
            options={
                "default_permissions": (),
                "constraints": [models.UniqueConstraint(fields=("fight", "log"), name="fightlog_unique_log_exclusion")],
            },
        ),
        migrations.RunPython(keep_exclusions, exclude_everywhere),
    ]
