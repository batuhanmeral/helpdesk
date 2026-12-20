"""Attribute confirmed and rejected resolutions to the responsible staff member."""

from .models import Status, Ticket, TicketActionType, TicketHistory


_RESOLUTION_CONFIRM_ACTIONS = frozenset({
    TicketActionType.RESOLUTION_CONFIRMED,
    TicketActionType.AUTO_CLOSED,
    TicketActionType.CLOSED,
})
_RESOLUTION_FAILURE_ACTIONS = frozenset({
    TicketActionType.RESOLUTION_REJECTED,
    TicketActionType.ESCALATED,
    TicketActionType.REOPENED,
})
_RESOLUTION_RELEVANT_ACTIONS = (
    TicketActionType.RESOLVED,
    TicketActionType.CLOSED,
    TicketActionType.RESOLUTION_CONFIRMED,
    TicketActionType.AUTO_CLOSED,
    TicketActionType.RESOLUTION_REJECTED,
    TicketActionType.ESCALATED,
    TicketActionType.REOPENED,
)


def user_resolution_stats(profile_user):
    candidate_ticket_ids = list(
        TicketHistory.objects
        .filter(
            actor=profile_user,
            action_type__in=(TicketActionType.RESOLVED, TicketActionType.CLOSED),
        )
        .values_list('ticket_id', flat=True)
        .distinct()
    )
    if not candidate_ticket_ids:
        return [], []

    history_rows = (
        TicketHistory.objects
        .filter(
            ticket_id__in=candidate_ticket_ids,
            action_type__in=_RESOLUTION_RELEVANT_ACTIONS,
        )
        .order_by('ticket_id', 'created_at', 'pk')
        .values('ticket_id', 'actor_id', 'action_type', 'created_at')
    )
    events_by_ticket = {}
    for row in history_rows:
        events_by_ticket.setdefault(row['ticket_id'], []).append(row)

    tickets_by_id = (
        Ticket.objects
        .filter(pk__in=candidate_ticket_ids)
        .select_related('category', 'department', 'sender')
        .in_bulk()
    )

    solved_list = []
    for ticket_id, events in events_by_ticket.items():
        ticket = tickets_by_id.get(ticket_id)
        if ticket is None:
            continue

        last_resolved_idx = None
        user_resolved_idx = None
        last_closed_idx = None
        user_closed_idx = None
        for idx, ev in enumerate(events):
            action = ev['action_type']
            if action == TicketActionType.RESOLVED:
                last_resolved_idx = idx
                if ev['actor_id'] == profile_user.pk:
                    user_resolved_idx = idx
            elif action == TicketActionType.CLOSED:
                last_closed_idx = idx
                if ev['actor_id'] == profile_user.pk:
                    user_closed_idx = idx

        if last_resolved_idx is not None:
            user_idx = user_resolved_idx if user_resolved_idx is not None else user_closed_idx
            if user_idx is None:
                continue
            is_last_resolver = user_resolved_idx == last_resolved_idx
            after = events[user_idx + 1:]
            has_failure = any(e['action_type'] in _RESOLUTION_FAILURE_ACTIONS for e in after)
            confirm_events = [e for e in after if e['action_type'] in _RESOLUTION_CONFIRM_ACTIONS]

            if is_last_resolver:
                if has_failure:
                    is_success = False
                    event_time = events[user_idx]['created_at']
                elif confirm_events:
                    is_success = True
                    event_time = confirm_events[-1]['created_at']
                else:
                    # Awaiting requester confirmation; do not mark as failed.
                    continue
            else:
                is_success = False
                event_time = events[user_idx]['created_at']
        else:
            # Legacy tickets that only have CLOSED events keep counting for their actor.
            if user_closed_idx is None:
                continue
            is_last_closer = user_closed_idx == last_closed_idx
            after = events[user_closed_idx + 1:]
            has_failure = any(e['action_type'] in _RESOLUTION_FAILURE_ACTIONS for e in after)
            confirm_events = [e for e in after if e['action_type'] in _RESOLUTION_CONFIRM_ACTIONS]

            if is_last_closer:
                if has_failure or ticket.resolution_confirmed is False:
                    is_success = False
                    event_time = events[user_closed_idx]['created_at']
                elif confirm_events or ticket.status == Status.CLOSED:
                    is_success = True
                    event_time = (
                        confirm_events[-1]['created_at']
                        if confirm_events
                        else events[user_closed_idx]['created_at']
                    )
                else:
                    continue
            else:
                is_success = False
                event_time = events[user_closed_idx]['created_at']

        solved_list.append({
            'ticket': ticket,
            'closed_at': event_time,
            'is_success': is_success,
        })
    solved_list.sort(key=lambda x: x['closed_at'], reverse=True)

    cat_buckets = {}
    NO_CATEGORY = '— Kategorisiz —'
    for entry in solved_list:
        cat = entry['ticket'].category
        key = cat.name if cat else NO_CATEGORY
        bucket = cat_buckets.setdefault(key, {'name': key, 'success': 0, 'failure': 0, 'total': 0})
        if entry['is_success']:
            bucket['success'] += 1
        else:
            bucket['failure'] += 1
        bucket['total'] += 1

    cat_stats = list(cat_buckets.values())
    for s in cat_stats:
        s['success_rate'] = round(s['success'] * 100 / s['total'], 1) if s['total'] else 0.0
    cat_stats.sort(key=lambda x: (-x['total'], x['name']))

    return solved_list, cat_stats
