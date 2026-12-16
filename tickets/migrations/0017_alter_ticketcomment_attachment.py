import tickets.validators
from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('tickets', '0016_backfill_first_response_at'),
    ]

    operations = [
        migrations.AlterField(
            model_name='ticketcomment',
            name='attachment',
            field=models.FileField(blank=True, null=True, upload_to='comment_attachments/%Y/%m/', validators=[tickets.validators.validate_file_extension, tickets.validators.validate_file_size, tickets.validators.validate_file_content], verbose_name='Dosya Eki'),
        ),
    ]
