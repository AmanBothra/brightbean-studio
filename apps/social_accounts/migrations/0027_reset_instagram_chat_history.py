"""Revisit Instagram conversations once to import previously skipped sent messages."""

from django.db import migrations, models


def reset_history(apps, schema_editor):
    SocialAccount = apps.get_model("social_accounts", "SocialAccount")
    SocialAccount.objects.filter(platform__in=("instagram", "instagram_login")).update(instagram_dm_poll_state={})


class Migration(migrations.Migration):
    dependencies = [("social_accounts", "0026_socialaccount_inbox_routine_cursor")]
    operations = [
        migrations.AddField(
            model_name="socialaccount",
            name="instagram_dm_last_synced_at",
            field=models.DateTimeField(blank=True, null=True),
        ),
        migrations.RunPython(reset_history, migrations.RunPython.noop),
    ]
