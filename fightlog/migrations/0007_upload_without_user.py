"""Uploads of deleted accounts went to one shared user, but a log has at most one upload per user. Now they have none."""

import django.db.models.deletion
from django.conf import settings
from django.db import migrations, models

from allianceauth.framework.api.user import get_sentinel_user


def leave_shared_user(apps, schema_editor):
    """Uploads of accounts that were deleted before this version."""
    uploads = apps.get_model("fightlog", "CombatLogUpload").objects
    uploads.filter(user__username="deleted").update(user=None)  # the name Alliance Auth gives the shared user


def back_to_shared_user(apps, schema_editor):
    """The older version needs a user for every upload. Runs on uninstalling too, which goes back through every step."""
    uploads = apps.get_model("fightlog", "CombatLogUpload").objects
    for upload in uploads.filter(user=None):
        shared = get_sentinel_user().pk
        if uploads.filter(log=upload.log_id, user=shared).exists():
            upload.delete()
        else:
            upload.user_id = shared
            upload.save(update_fields=["user"])


class Migration(migrations.Migration):

    dependencies = [
        migrations.swappable_dependency(settings.AUTH_USER_MODEL),
        ("fightlog", "0006_remove_combatlog_excluded"),
    ]

    operations = [
        migrations.AlterField(
            model_name="combatlogupload",
            name="user",
            field=models.ForeignKey(
                blank=True,
                null=True,
                on_delete=django.db.models.deletion.SET_NULL,
                related_name="+",
                to=settings.AUTH_USER_MODEL,
            ),
        ),
        migrations.RunPython(leave_shared_user, back_to_shared_user),
    ]
