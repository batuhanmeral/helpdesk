from django.db import migrations
from django.db.models import Q
from django.utils import timezone


def release_orphans(apps, schema_editor):
    """Reopen in-progress tickets that nobody can work on.

    Deleting, deactivating or demoting an agent used to leave their tickets in
    progress. The views now release them, so this only repairs older rows.
    """
    Ticket = apps.get_model('tickets', 'Ticket')
    TicketHistory = apps.get_model('tickets', 'TicketHistory')
    ids = list(
        Ticket.objects
        .filter(status='IN_PROGRESS')
        .filter(
            Q(assigned_to__isnull=True)
            | Q(assigned_to__is_active=False)
            | Q(assigned_to__role='EMPLOYEE')
        )
        .values_list('pk', flat=True)
    )
    Ticket.objects.filter(pk__in=ids).update(
        status='OPEN', assigned_to=None, updated_at=timezone.now(),
    )
    TicketHistory.objects.bulk_create([
        TicketHistory(
            ticket_id=pk,
            action='Atanan personel uygun olmadığı için bilet açık duruma alındı.',
            action_type='UNASSIGNED',
        )
        for pk in ids
    ], batch_size=500)


class Migration(migrations.Migration):

    dependencies = [
        ('identity', '0007_user_session_revision'),
        ('tickets', '0017_alter_ticketcomment_attachment'),
    ]

    operations = [
        migrations.RunPython(release_orphans, migrations.RunPython.noop),
    ]
