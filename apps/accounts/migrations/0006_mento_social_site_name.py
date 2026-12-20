from django.db import migrations


def rename_default_site(apps, schema_editor):
    site = apps.get_model("sites", "Site")
    site.objects.using(schema_editor.connection.alias).filter(pk=1, name="Brightbean").update(name="Mento Social")


def restore_default_site(apps, schema_editor):
    site = apps.get_model("sites", "Site")
    site.objects.using(schema_editor.connection.alias).filter(pk=1, name="Mento Social").update(name="Brightbean")


class Migration(migrations.Migration):
    dependencies = [
        ("accounts", "0005_add_review_banner_dismissed_at"),
    ]
    operations = [migrations.RunPython(rename_default_site, restore_default_site)]
