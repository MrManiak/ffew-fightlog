from django.db import migrations


class Migration(migrations.Migration):

    dependencies = [
        ("fightlog", "0005_log_exclusions"),
    ]

    operations = [
        migrations.RemoveField(model_name="combatlog", name="excluded"),
        migrations.RemoveField(model_name="combatlog", name="excluded_at"),
        migrations.RemoveField(model_name="combatlog", name="excluded_by"),
        migrations.RemoveField(model_name="combatlog", name="excluded_reason"),
    ]
