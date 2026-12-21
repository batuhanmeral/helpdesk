"""Release in-progress ticket assignments when assignees can no longer work."""

from django.utils import timezone

from identity.audit import AuditCategory, audit_log
from identity.models import Role, User
from notifications.models import Notification

from .models import Status, Ticket, TicketActionType, TicketHistory


def release_assigned_tickets(users, *, actor=None, reason='Atama kaldırıldı.', request=None):
    """Release IN_PROGRESS tickets assigned to any of ``users``.

    Must be called inside the caller's ``transaction.atomic()`` block after any
    user row locks so ticket locks are always acquired after user locks and all
    writes roll back together.
    """
    user_ids = {
        getattr(user, 'pk', user)
        for user in users
        if getattr(user, 'pk', user) is not None
    }
    if not user_ids:
        return 0

    tickets = list(
        Ticket.objects
        .select_for_update(of=('self',))
        .select_related('department')
        .filter(assigned_to_id__in=user_ids, status=Status.IN_PROGRESS)
        .order_by('pk')
    )
    if not tickets:
        return 0

    now = timezone.now()
    ticket_pks = [ticket.pk for ticket in tickets]
    Ticket.objects.filter(pk__in=ticket_pks).update(
        assigned_to=None,
        status=Status.OPEN,
        updated_at=now,
    )

    action_text = reason[:200]
    history_rows = []
    for ticket in tickets:
        ticket.assigned_to = None
        ticket.status = Status.OPEN
        ticket.updated_at = now
        history_rows.append(
            TicketHistory(
                ticket=ticket,
                actor=actor,
                action=action_text,
                action_type=TicketActionType.UNASSIGNED,
            )
        )
    TicketHistory.objects.bulk_create(history_rows)

    for ticket in tickets:
        audit_log(
            request,
            AuditCategory.TICKET,
            action_text,
            actor=actor,
            ticket=ticket,
            department=ticket.department,
            target=ticket,
        )

    department_ids = {
        ticket.department_id for ticket in tickets if ticket.department_id is not None
    }
    recipients_by_department = {}
    if department_ids:
        recipients = (
            User.objects
            .filter(
                department_id__in=department_ids,
                role__in=[Role.AGENT, Role.MANAGER],
                is_active=True,
            )
            .exclude(pk__in=user_ids)
            .only('id', 'department_id')
        )
        for recipient in recipients:
            recipients_by_department.setdefault(recipient.department_id, []).append(recipient)

    notifications = []
    for ticket in tickets:
        if ticket.department_id is None:
            continue
        message = (
            f'"{ticket.subject}" (#{ticket.pk}) bileti yeniden açık duruma alındı: {reason}'
        )
        for recipient in recipients_by_department.get(ticket.department_id, ()):
            notifications.append(
                Notification(recipient=recipient, ticket=ticket, message=message)
            )
    if notifications:
        Notification.objects.bulk_create(notifications)

    return len(tickets)
