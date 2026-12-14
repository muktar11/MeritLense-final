"""Remove package feature bullets that describe features no package
actually provides (management decision, 14 Dec 2026: remove non-functional
features from package settings rather than build them):

- "Task observation support": no task definitions or employer screens exist;
- "Behavioral indicators": not a package feature (never gated by package);
- "Audit trails": the audit log is internal (admin only), not a customer feature.
"""
from django.db import migrations

UNBACKED = {"task observation support", "behavioral indicators", "behavioural indicators", "audit trails"}


def remove_bullets(apps, schema_editor):
    Price = apps.get_model("payments", "Price")
    for price in Price.objects.all():
        features = price.features or {}
        bullets = features.get("bullets")
        if not isinstance(bullets, list):
            continue
        kept = [b for b in bullets if not (isinstance(b, str) and b.strip().lower() in UNBACKED)]
        if kept != bullets:
            features["bullets"] = kept
            price.features = features
            price.save(update_fields=["features"])


class Migration(migrations.Migration):
    dependencies = [
        ("payments", "0022_remove_unused_package_settings"),
    ]

    operations = [
        migrations.RunPython(remove_bullets, migrations.RunPython.noop),
    ]
