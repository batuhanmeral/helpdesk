"""Business time calculations for ticket deadlines and reports."""

from datetime import time, timedelta

from django.utils import timezone


WORK_DAY_START = time(9, 0)
WORK_DAY_END = time(18, 0)
WORK_DAYS = frozenset({0, 1, 2, 3, 4})


def _next_work_day_start(dt):
    nxt = (dt + timedelta(days=1)).replace(
        hour=WORK_DAY_START.hour, minute=WORK_DAY_START.minute, second=0, microsecond=0
    )
    return nxt


def add_business_hours(start, hours):
    remaining = timedelta(hours=hours)
    cur = timezone.localtime(start)
    while remaining > timedelta(0):
        if cur.weekday() not in WORK_DAYS:
            cur = _next_work_day_start(cur)
            continue
        day_start = cur.replace(hour=WORK_DAY_START.hour, minute=WORK_DAY_START.minute, second=0, microsecond=0)
        day_end = cur.replace(hour=WORK_DAY_END.hour, minute=WORK_DAY_END.minute, second=0, microsecond=0)
        if cur < day_start:
            cur = day_start
        if cur >= day_end:
            cur = _next_work_day_start(cur)
            continue
        available = day_end - cur
        if remaining <= available:
            return cur + remaining
        remaining -= available
        cur = _next_work_day_start(cur)
    return cur


def business_seconds_between(start, end):
    start = timezone.localtime(start)
    end = timezone.localtime(end)
    if end <= start:
        return 0
    total = 0.0
    cur = start
    while cur < end:
        if cur.weekday() in WORK_DAYS:
            day_start = cur.replace(hour=WORK_DAY_START.hour, minute=WORK_DAY_START.minute, second=0, microsecond=0)
            day_end = cur.replace(hour=WORK_DAY_END.hour, minute=WORK_DAY_END.minute, second=0, microsecond=0)
            seg_start = max(cur, day_start)
            seg_end = min(end, day_end)
            if seg_end > seg_start:
                total += (seg_end - seg_start).total_seconds()
        cur = (cur + timedelta(days=1)).replace(hour=0, minute=0, second=0, microsecond=0)
    return total


def format_duration_short(seconds):
    secs = int(seconds or 0)
    if secs <= 0:
        return '—'
    days, rem = divmod(secs, 86400)
    hours, rem = divmod(rem, 3600)
    minutes = rem // 60
    if days:
        return f'{days} gün {hours} saat' if hours else f'{days} gün'
    if hours:
        return f'{hours} saat {minutes} dk' if minutes else f'{hours} saat'
    return f'{minutes} dk' if minutes else '< 1 dk'
