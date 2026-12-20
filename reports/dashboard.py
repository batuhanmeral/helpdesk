"""Dashboard metrics for a single filtered, permission-scoped ticket queryset."""

from collections import defaultdict
from dataclasses import dataclass
from datetime import datetime, time, timedelta

from django.db.models import Avg, Count, DurationField, ExpressionWrapper, F, Q
from django.db.models.functions import TruncDay, TruncMonth, TruncWeek
from django.utils import timezone

from departments.models import Department
from identity.models import Role, User
from tickets.business_hours import add_business_hours, business_seconds_between, format_duration_short
from tickets.models import FIRST_RESPONSE_SLA_HOURS, Priority, Status


_TRUNC_MAP = {
    'day': TruncDay,
    'week': TruncWeek,
    'month': TruncMonth,
}

_LABEL_FORMAT = {
    'day': '%d.%m',
    'week': '%d.%m',
    'month': '%b %Y',
}


def build_dashboard(ticket_qs, user, *, granularity, date_from=None, date_to=None):
    sla, by_department, by_category, by_agent = _sla_counts(ticket_qs)
    response_stats, response_by_agent = _first_response_stats(ticket_qs)
    context = {
        **_ticket_summary(ticket_qs),
        **sla.summary(),
        'sla_met': sla.total - sla.breaches,
        **response_stats,
        **_customer_satisfaction(ticket_qs),
        'anomalies': _detect_category_anomalies(ticket_qs),
        'top_categories': _top_categories(ticket_qs, by_category),
        'category_scorecards': _category_scorecards(ticket_qs),
        'outgoing_dept_matrix': _outgoing_department_matrix(ticket_qs),
        'top_senders': _top_senders(ticket_qs),
    }
    trend_labels, trend_opened, trend_closed = _build_trend(ticket_qs, granularity, date_from, date_to)
    context['trend_labels'] = trend_labels
    context['trend_opened'] = trend_opened
    context['trend_closed'] = trend_closed
    context['granularity'] = granularity

    departments = _department_stats(ticket_qs, user, by_department)
    context['departments'] = departments

    context['dept_names'] = [d['name'] for d in departments]
    context['dept_open'] = [d['open'] for d in departments]
    context['dept_in_progress'] = [d['in_progress'] for d in departments]
    context['dept_closed'] = [d['closed'] for d in departments]
    context['dept_escalated'] = [d['escalated'] for d in departments]

    personnel = _personnel_stats(ticket_qs, user, by_agent, response_by_agent)
    context['personnel'] = personnel

    csat_ranked = sorted(
        [p for p in personnel if p['avg_csat'] is not None],
        key=lambda p: -p['avg_csat'],
    )[:10]
    reopen_ranked = sorted(
        [p for p in personnel if p['reopen_rate_pct'] is not None and p['reopened'] > 0],
        key=lambda p: -p['reopen_rate_pct'],
    )[:10]
    context['personnel_csat_ranked'] = csat_ranked
    context['personnel_reopen_ranked'] = reopen_ranked

    context['chart_data'] = {
        'trend_labels': trend_labels,
        'trend_opened': trend_opened,
        'trend_closed': trend_closed,
        'status_counts': [
            context['open_count'],
            context['in_progress_count'],
            context['resolved_count'],
            context['closed_count'],
            context['escalated_count'],
        ],
        'csat_histogram': context['csat_histogram'],
        'category_names': [c['name'] for c in context['top_categories']],
        'category_counts': [c['ticket_count'] for c in context['top_categories']],
        'dept_names': context['dept_names'],
        'dept_open': context['dept_open'],
        'dept_in_progress': context['dept_in_progress'],
        'dept_closed': context['dept_closed'],
        'dept_escalated': context['dept_escalated'],
    }

    return context


def _ticket_summary(ticket_qs):
    context = {}
    status_counts = dict(
        ticket_qs.values_list('status').annotate(c=Count('id'))
    )
    total = sum(status_counts.values())
    context['total_tickets'] = total
    context['open_count'] = status_counts.get(Status.OPEN, 0)
    context['in_progress_count'] = status_counts.get(Status.IN_PROGRESS, 0)
    context['resolved_count'] = status_counts.get(Status.RESOLVED, 0)
    context['closed_count'] = status_counts.get(Status.CLOSED, 0)
    context['escalated_count'] = status_counts.get(Status.ESCALATED, 0)
    reopened_count = ticket_qs.filter(reopen_count__gt=0).count()
    context['reopened_count'] = reopened_count
    context['reopen_rate_pct'] = (
        round(reopened_count / total * 100, 1) if total else None
    )
    return context


@dataclass
class _SlaCounts:
    total: int = 0
    breaches: int = 0

    def record(self, breached):
        self.total += 1
        if breached:
            self.breaches += 1

    @property
    def compliance_pct(self):
        if self.total:
            return round((self.total - self.breaches) / self.total * 100, 1)
        return None

    def summary(self):
        return {
            'sla_total': self.total,
            'sla_breach': self.breaches,
            'sla_compliance_pct': self.compliance_pct,
        }


def _sla_counts(ticket_qs):
    overall = _SlaCounts()
    departments = defaultdict(_SlaCounts)
    categories = defaultdict(_SlaCounts)
    agents = defaultdict(_SlaCounts)
    closed_qs = ticket_qs.filter(
        status=Status.CLOSED, closed_at__isnull=False
    )
    for row in closed_qs.values(
        'closed_at', 'sla_due_at', 'department_id', 'category_id', 'assigned_to_id'
    ):
        breached = bool(row['sla_due_at'] and row['closed_at'] > row['sla_due_at'])
        overall.record(breached)
        departments[row['department_id']].record(breached)
        if row['category_id'] is not None:
            categories[row['category_id']].record(breached)
        if row['assigned_to_id'] is not None:
            agents[row['assigned_to_id']].record(breached)
    return overall, departments, categories, agents


def _first_response_stats(ticket_qs):
    # Use business hours for both answered tickets and pending deadlines.
    context = {}
    frt_total_seconds = 0.0
    frt_count = 0
    frt_breach = 0
    agent_frt_seconds = defaultdict(float)
    agent_frt_count = defaultdict(int)
    for row in ticket_qs.filter(first_response_at__isnull=False).values(
        'created_at', 'first_response_at', 'priority', 'assigned_to_id'
    ):
        secs = business_seconds_between(row['created_at'], row['first_response_at'])
        frt_total_seconds += secs
        frt_count += 1
        target_hours = FIRST_RESPONSE_SLA_HOURS.get(
            row['priority'], FIRST_RESPONSE_SLA_HOURS[Priority.NORMAL]
        )
        if row['first_response_at'] > add_business_hours(row['created_at'], target_hours):
            frt_breach += 1
        aid = row['assigned_to_id']
        if aid is not None:
            agent_frt_seconds[aid] += secs
            agent_frt_count[aid] += 1

    context['frt_count'] = frt_count
    context['frt_breach'] = frt_breach
    context['frt_avg_label'] = (
        format_duration_short(frt_total_seconds / frt_count) if frt_count else None
    )
    context['frt_compliance_pct'] = (
        round((frt_count - frt_breach) / frt_count * 100, 1) if frt_count else None
    )
    now = timezone.now()
    awaiting_breached = 0
    for row in ticket_qs.filter(first_response_at__isnull=True).exclude(
        status__in=[Status.CLOSED, Status.ESCALATED]
    ).values('created_at', 'priority'):
        target_hours = FIRST_RESPONSE_SLA_HOURS.get(
            row['priority'], FIRST_RESPONSE_SLA_HOURS[Priority.NORMAL]
        )
        if now > add_business_hours(row['created_at'], target_hours):
            awaiting_breached += 1
    context['frt_awaiting_breached'] = awaiting_breached
    averages = {
        pk: format_duration_short(agent_frt_seconds[pk] / count)
        for pk, count in agent_frt_count.items()
    }
    return context, averages


def _customer_satisfaction(ticket_qs):
    context = {}
    csat_qs = ticket_qs.filter(status=Status.CLOSED, csat_rating__isnull=False)
    csat_count = csat_qs.count()
    csat_avg = csat_qs.aggregate(avg=Avg('csat_rating'))['avg']
    context['csat_average'] = round(csat_avg, 2) if csat_avg is not None else None
    context['csat_count'] = csat_count
    csat_dist = dict(
        csat_qs.values_list('csat_rating').annotate(c=Count('id'))
    )
    context['csat_histogram'] = [csat_dist.get(i, 0) for i in range(1, 6)]
    return context


def _department_stats(ticket_qs, user, sla):
    if user.role == Role.ADMIN:
        dept_qs = Department.objects.all()
    elif user.department_id:
        dept_qs = Department.objects.filter(pk=user.department_id)
    else:
        dept_qs = Department.objects.none()

    dept_status_rows = (
        ticket_qs.values('department_id')
        .annotate(
            total=Count('id'),
            open_c=Count('id', filter=Q(status=Status.OPEN)),
            in_progress_c=Count('id', filter=Q(status=Status.IN_PROGRESS)),
            resolved_c=Count('id', filter=Q(status=Status.RESOLVED)),
            closed_c=Count('id', filter=Q(status=Status.CLOSED)),
            escalated_c=Count('id', filter=Q(status=Status.ESCALATED)),
            avg_dur=Avg(
                ExpressionWrapper(
                    F('closed_at') - F('created_at'),
                    output_field=DurationField(),
                ),
                filter=Q(status=Status.CLOSED, closed_at__isnull=False),
            ),
        )
    )
    dept_status_map = {r['department_id']: r for r in dept_status_rows}

    departments = []
    for dept in dept_qs.order_by('name'):
        stats = dept_status_map.get(dept.pk, {})
        total_d = stats.get('total', 0)
        avg_dur = stats.get('avg_dur')
        departments.append({
            'pk': dept.pk,
            'name': dept.name,
            'total': total_d,
            'open': stats.get('open_c', 0),
            'in_progress': stats.get('in_progress_c', 0),
            'resolved': stats.get('resolved_c', 0),
            'closed': stats.get('closed_c', 0),
            'escalated': stats.get('escalated_c', 0),
            'avg_hours': round(avg_dur.total_seconds() / 3600, 1) if avg_dur else None,
            **sla[dept.pk].summary(),
        })
    return departments


def _top_categories(ticket_qs, sla):
    top_cat_rows = (
        ticket_qs.filter(category__isnull=False)
        .values('category_id', 'category__name', 'category__department__name')
        .annotate(ticket_count=Count('id'))
        .order_by('-ticket_count')[:10]
    )
    return [
        {
            'pk': r['category_id'],
            'name': r['category__name'],
            'department_name': r['category__department__name'] or '\u2014',
            'ticket_count': r['ticket_count'],
            **sla[r['category_id']].summary(),
        }
        for r in top_cat_rows
    ]


def _personnel_stats(ticket_qs, user, sla, response_by_agent):
    if user.role == Role.ADMIN:
        user_qs = User.objects.filter(role=Role.AGENT, is_active=True)
    elif user.department_id:
        user_qs = User.objects.filter(
            role=Role.AGENT, is_active=True, department_id=user.department_id
        )
    else:
        user_qs = User.objects.none()

    agent_rows = (
        ticket_qs.filter(assigned_to__isnull=False)
        .values('assigned_to_id')
        .annotate(
            active=Count('id', filter=Q(status=Status.IN_PROGRESS)),
            resolved=Count('id', filter=Q(status=Status.RESOLVED)),
            closed=Count('id', filter=Q(status=Status.CLOSED)),
            escalated=Count('id', filter=Q(status=Status.ESCALATED)),
            reopened=Count('id', filter=Q(reopen_count__gt=0)),
            total=Count('id'),
            avg_dur=Avg(
                ExpressionWrapper(
                    F('closed_at') - F('created_at'),
                    output_field=DurationField(),
                ),
                filter=Q(status=Status.CLOSED, closed_at__isnull=False),
            ),
            avg_csat=Avg('csat_rating', filter=Q(csat_rating__isnull=False)),
        )
    )
    agent_map = {r['assigned_to_id']: r for r in agent_rows}

    personnel = []
    for u in user_qs.select_related('department').order_by('first_name', 'last_name'):
        row = agent_map.get(u.pk, {})
        avg_dur = row.get('avg_dur')
        avg_csat = row.get('avg_csat')
        tot = row.get('total', 0)
        reopened = row.get('reopened', 0)
        personnel.append({
            'pk': u.pk,
            'name': u.get_full_name() or u.username,
            'department': u.department.name if u.department else '\u2014',
            'avg_frt_label': response_by_agent.get(u.pk),
            'active': row.get('active', 0),
            'resolved': row.get('resolved', 0),
            'closed': row.get('closed', 0),
            'escalated': row.get('escalated', 0),
            'reopened': reopened,
            'reopen_rate_pct': round(reopened / tot * 100, 1) if tot else None,
            'avg_hours': round(avg_dur.total_seconds() / 3600, 1) if avg_dur else None,
            'avg_csat': round(avg_csat, 2) if avg_csat else None,
            'sla_compliance_pct': sla[u.pk].compliance_pct,
        })
    return personnel


def _category_scorecards(ticket_qs):
    scorecard_rows = (
        ticket_qs.filter(assigned_to__isnull=False, category__isnull=False)
        .values(
            'category_id',
            'category__name',
            'category__department__name',
            'assigned_to_id',
            'assigned_to__first_name',
            'assigned_to__last_name',
            'assigned_to__username',
        )
        .annotate(
            c=Count('id'),
            closed_c=Count('id', filter=Q(status=Status.CLOSED)),
            clean_c=Count('id', filter=Q(status=Status.CLOSED, reopen_count=0)),
            avg_dur=Avg(
                ExpressionWrapper(
                    F('closed_at') - F('created_at'),
                    output_field=DurationField(),
                ),
                filter=Q(status=Status.CLOSED, closed_at__isnull=False),
            ),
        )
    )
    cat_cards = {}
    for r in scorecard_rows:
        cid = r['category_id']
        card = cat_cards.get(cid)
        if card is None:
            card = cat_cards[cid] = {
                'category_id': cid,
                'category_name': r['category__name'],
                'department_name': r['category__department__name'] or '\u2014',
                'total': 0,
                'agents': [],
            }
        card['total'] += r['c']
        closed_c = r['closed_c']
        card['agents'].append({
            'agent_id': r['assigned_to_id'],
            'agent_name': (
                f"{r['assigned_to__first_name']} {r['assigned_to__last_name']}".strip()
                or r['assigned_to__username']
            ),
            'count': r['c'],
            'avg_hours': (
                round(r['avg_dur'].total_seconds() / 3600, 1) if r['avg_dur'] else None
            ),
            'correct_rate': (
                round(r['clean_c'] / closed_c * 100, 1) if closed_c else None
            ),
        })
    for card in cat_cards.values():
        card['agents'].sort(key=lambda a: -a['count'])
    return sorted(
        cat_cards.values(), key=lambda c: -c['total']
    )[:10]


def _outgoing_department_matrix(ticket_qs):
    outgoing_rows = (
        ticket_qs.filter(sender__department__isnull=False, category__isnull=False)
        .values(
            'sender__department__name',
            'category__name',
            'category__department__name',
        )
        .annotate(c=Count('id'))
        .order_by('-c')[:60]
    )
    return [
        {
            'sender_dept': r['sender__department__name'],
            'category_name': r['category__name'],
            'category_dept': r['category__department__name'] or '\u2014',
            'count': r['c'],
        }
        for r in outgoing_rows
    ]


def _top_senders(ticket_qs):
    top_senders = (
        ticket_qs.values(
            'sender_id',
            'sender__first_name',
            'sender__last_name',
            'sender__username',
            'sender__department__name',
        )
        .annotate(c=Count('id'))
        .order_by('-c')[:10]
    )
    return [
        {
            'pk': r['sender_id'],
            'name': (
                f"{r['sender__first_name']} {r['sender__last_name']}".strip()
                or r['sender__username']
            ),
            'department': r['sender__department__name'] or '\u2014',
            'count': r['c'],
        }
        for r in top_senders
    ]


def _build_trend(ticket_qs, granularity, date_from, date_to):
    trunc_cls = _TRUNC_MAP.get(granularity, TruncMonth)
    label_fmt = _LABEL_FORMAT.get(granularity, '%b %Y')
    now = timezone.now()

    if date_from and date_to:
        start_dt = timezone.make_aware(datetime.combine(date_from, time.min))
        end_dt = timezone.make_aware(datetime.combine(date_to, time.max))
    else:
        end_dt = now
        if granularity == 'day':
            start_dt = now - timedelta(days=14)
        elif granularity == 'week':
            start_dt = now - timedelta(weeks=8)
        else:
            start_dt = now - timedelta(days=180)

    opened_rows = (
        ticket_qs.filter(created_at__gte=start_dt, created_at__lte=end_dt)
        .annotate(b=trunc_cls('created_at'))
        .values('b').annotate(c=Count('id')).order_by('b')
    )
    closed_rows = (
        ticket_qs.filter(
            status=Status.CLOSED,
            closed_at__isnull=False,
            closed_at__gte=start_dt,
            closed_at__lte=end_dt,
        )
        .annotate(b=trunc_cls('closed_at'))
        .values('b').annotate(c=Count('id')).order_by('b')
    )

    opened_map = {r['b']: r['c'] for r in opened_rows}
    closed_map = {r['b']: r['c'] for r in closed_rows}

    buckets = _generate_buckets(start_dt, end_dt, granularity)
    labels = [b.strftime(label_fmt) for b in buckets]
    opened = [opened_map.get(b, 0) for b in buckets]
    closed = [closed_map.get(b, 0) for b in buckets]
    return labels, opened, closed


def _generate_buckets(start, end, granularity):
    start = timezone.localtime(start)
    end = timezone.localtime(end)
    buckets = []
    if granularity == 'day':
        cur = start.replace(hour=0, minute=0, second=0, microsecond=0)
        end_norm = end.replace(hour=0, minute=0, second=0, microsecond=0)
        while cur <= end_norm:
            buckets.append(cur)
            cur += timedelta(days=1)
    elif granularity == 'week':
        cur = start.replace(hour=0, minute=0, second=0, microsecond=0)
        cur -= timedelta(days=cur.weekday())
        end_norm = end.replace(hour=0, minute=0, second=0, microsecond=0)
        while cur <= end_norm:
            buckets.append(cur)
            cur += timedelta(weeks=1)
    else:
        cur = start.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
        end_norm = end.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
        while cur <= end_norm:
            buckets.append(cur)
            year = cur.year + (1 if cur.month == 12 else 0)
            month = 1 if cur.month == 12 else cur.month + 1
            cur = cur.replace(year=year, month=month)
    return buckets


def _detect_category_anomalies(ticket_qs, min_current=5, threshold_pct=40):
    now = timezone.now()
    cur_start = now - timedelta(days=7)
    prev_start = now - timedelta(days=14)

    cur = list(
        ticket_qs.filter(created_at__gte=cur_start, category__isnull=False)
        .values('category__name')
        .annotate(c=Count('id'))
    )
    prev = dict(
        ticket_qs.filter(
            created_at__gte=prev_start,
            created_at__lt=cur_start,
            category__isnull=False,
        )
        .values_list('category__name')
        .annotate(c=Count('id'))
    )

    alerts = []
    for row in cur:
        name = row['category__name']
        c = row['c']
        if c < min_current:
            continue
        p = prev.get(name, 0)
        if p == 0:
            alerts.append({
                'category': name, 'current': c, 'previous': 0,
                'change_pct': None, 'is_new_trend': True,
            })
        else:
            change = (c - p) / p * 100
            if change >= threshold_pct:
                alerts.append({
                    'category': name, 'current': c, 'previous': p,
                    'change_pct': round(change, 0), 'is_new_trend': False,
                })

    alerts.sort(key=lambda x: (-(x['change_pct'] or 9999), -x['current']))
    return alerts
