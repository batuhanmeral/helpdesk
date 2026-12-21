from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('identity', '0006_auditlog'),
    ]

    operations = [
        migrations.AddField(
            model_name='user',
            name='session_revision',
            field=models.UUIDField(editable=False, null=True),
        ),
    ]
