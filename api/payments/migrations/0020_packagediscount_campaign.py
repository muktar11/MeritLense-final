from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('payments', '0019_package_discount'),
    ]

    operations = [
        migrations.AddField(
            model_name='packagediscount',
            name='campaign',
            field=models.UUIDField(blank=True, db_index=True, null=True),
        ),
    ]
