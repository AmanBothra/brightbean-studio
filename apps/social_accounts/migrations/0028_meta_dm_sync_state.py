"""Share the persisted DM walk state across Facebook and Instagram accounts."""

from django.db import migrations


class Migration(migrations.Migration):
    dependencies = [("social_accounts", "0027_reset_instagram_chat_history")]
    operations = [
        migrations.RenameField(
            model_name="socialaccount",
            old_name="instagram_dm_poll_state",
            new_name="meta_dm_poll_state",
        ),
        migrations.RenameField(
            model_name="socialaccount",
            old_name="instagram_dm_last_synced_at",
            new_name="meta_dm_last_synced_at",
        ),
    ]
