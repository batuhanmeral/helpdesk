from datetime import datetime, timedelta
from unittest.mock import patch
from zoneinfo import ZoneInfo

from django.core.management import call_command
from django.db import DatabaseError
from django.test import SimpleTestCase, TestCase
from django.utils import timezone

from identity.models import Role, User
from notifications.models import Notification
from tickets.business_hours import (
    add_business_hours,
    business_seconds_between,
    format_duration_short,
)
from tickets.models import Priority, Status, Ticket, TicketQuerySet

from .factories import TicketFactoryMixin

TZ = ZoneInfo('Europe/Istanbul')


def dt(year, month, day, hour, minute=0):
    return datetime(year, month, day, hour, minute, tzinfo=TZ)


# 2026-01-05 Pazartesi
def MON(h, m=0):
    return dt(2026, 1, 5, h, m)


def TUE(h, m=0):
    return dt(2026, 1, 6, h, m)


def WED(h, m=0):
    return dt(2026, 1, 7, h, m)


def FRI(h, m=0):
    return dt(2026, 1, 9, h, m)


def SAT(h, m=0):
    return dt(2026, 1, 10, h, m)


def SUN(h, m=0):
    return dt(2026, 1, 11, h, m)


def NEXT_MON(h, m=0):
    return dt(2026, 1, 12, h, m)


class AddBusinessHoursTests(SimpleTestCase):

    def test_within_single_work_day(self):
        self.assertEqual(add_business_hours(MON(10), 4), MON(14))

    def test_spills_over_to_next_work_day(self):
        # Pazartesi 16:00 + 4s -> 2s aynı gün (18:00'e kadar), 2s Salı 09:00'dan
        self.assertEqual(add_business_hours(MON(16), 4), TUE(11))

    def test_spans_weekend(self):
        # Cuma 17:00 + 4s -> 1s Cuma, kalan 3s Pazartesi
        self.assertEqual(add_business_hours(FRI(17), 4), NEXT_MON(12))

    def test_start_on_weekend_moves_to_monday(self):
        self.assertEqual(add_business_hours(SAT(12), 4), NEXT_MON(13))
        self.assertEqual(add_business_hours(SUN(9), 4), NEXT_MON(13))

    def test_start_before_work_hours_clamps_to_day_start(self):
        self.assertEqual(add_business_hours(MON(7, 30), 4), MON(13))

    def test_start_after_work_hours_moves_to_next_day(self):
        self.assertEqual(add_business_hours(MON(19), 2), TUE(11))

    def test_multi_day_sla(self):
        # 24 iş saati, günde 9 saat: Pzt 9 + Sal 9 + Çar 6 -> Çarşamba 15:00
        self.assertEqual(add_business_hours(MON(9), 24), WED(15))


class BusinessSecondsBetweenTests(SimpleTestCase):

    def test_same_day(self):
        self.assertEqual(business_seconds_between(MON(10), MON(12)), 7200)

    def test_end_before_start_is_zero(self):
        self.assertEqual(business_seconds_between(MON(12), MON(10)), 0)

    def test_ignores_weekend(self):
        self.assertEqual(business_seconds_between(SAT(10), SUN(15)), 0)

    def test_spans_weekend(self):
        # Cuma 17:00-18:00 (1s) + Pazartesi 09:00-10:00 (1s)
        self.assertEqual(business_seconds_between(FRI(17), NEXT_MON(10)), 7200)

    def test_clamps_to_work_hours(self):
        self.assertEqual(business_seconds_between(MON(8), MON(10)), 3600)
        self.assertEqual(business_seconds_between(MON(17), MON(20)), 3600)


class TicketSlaTests(TicketFactoryMixin, TestCase):

    @classmethod
    def setUpTestData(cls):
        cls.dept = cls.create_department()
        cls.employee = cls.create_user('calisan', Role.EMPLOYEE)

    def test_save_sets_sla_due_date(self):
        ticket = self.create_ticket(self.employee, self.dept, priority=Priority.URGENT)
        self.assertIsNotNone(ticket.sla_due_at)
        self.assertGreater(ticket.sla_due_at, ticket.created_at)

    def test_priority_orders_sla_due_dates(self):
        urgent = self.create_ticket(self.employee, self.dept, priority=Priority.URGENT)
        low = self.create_ticket(self.employee, self.dept, priority=Priority.LOW)
        self.assertLess(urgent.sla_due_at, low.sla_due_at)

    def test_priority_change_recomputes_sla_even_with_update_fields(self):
        ticket = self.create_ticket(self.employee, self.dept, priority=Priority.LOW)
        old_due = ticket.sla_due_at
        old_updated = ticket.updated_at
        ticket.priority = Priority.URGENT
        ticket.save(update_fields=['priority'])
        ticket.refresh_from_db()
        self.assertLess(ticket.sla_due_at, old_due)
        self.assertGreater(ticket.updated_at, old_updated)

    def test_resolved_ticket_is_never_overdue(self):
        ticket = self.create_ticket(self.employee, self.dept)
        ticket.status = Status.RESOLVED
        ticket.sla_due_at = ticket.created_at - timedelta(hours=1)
        self.assertFalse(ticket.is_overdue)


class FirstResponseTimeTests(TicketFactoryMixin, TestCase):

    @classmethod
    def setUpTestData(cls):
        cls.dept = cls.create_department()
        cls.employee = cls.create_user('calisan', Role.EMPLOYEE)
        cls.agent = cls.create_user('ajan', Role.AGENT, cls.dept)

    def test_new_ticket_has_no_first_response(self):
        ticket = self.create_ticket(self.employee, self.dept)
        self.assertIsNone(ticket.first_response_at)
        self.assertTrue(ticket.awaiting_first_response)
        self.assertEqual(ticket.first_response_label, '—')

    def test_mark_first_response_is_idempotent(self):
        ticket = self.create_ticket(self.employee, self.dept)
        first = ticket.created_at + timedelta(hours=1)
        self.assertTrue(ticket.mark_first_response(at=first))
        # İkinci yanıt metriği bozmamalı — ilk damga korunur.
        self.assertFalse(ticket.mark_first_response(at=first + timedelta(hours=5)))
        ticket.refresh_from_db()
        self.assertEqual(ticket.first_response_at, first)

    def test_stale_first_response_loses_and_refreshes(self):
        ticket = self.create_ticket(self.employee, self.dept)
        stale = Ticket.objects.get(pk=ticket.pk)
        first = ticket.created_at + timedelta(minutes=1)
        self.assertTrue(ticket.mark_first_response(at=first))
        self.assertGreater(ticket.updated_at, stale.updated_at)
        self.assertFalse(stale.mark_first_response(at=first + timedelta(minutes=5)))
        self.assertEqual(stale.first_response_at, first)
        self.assertEqual(stale.updated_at, ticket.updated_at)
        ticket.refresh_from_db()
        self.assertEqual(ticket.first_response_at, first)

    def test_stale_resolution_preserves_first_response(self):
        ticket = self.create_ticket(self.employee, self.dept)
        stale = Ticket.objects.get(pk=ticket.pk)
        ticket.mark_first_response(at=ticket.created_at)
        stale.mark_resolved()
        self.assertEqual(stale.first_response_at, ticket.created_at)
        stale.refresh_from_db()
        self.assertEqual(stale.first_response_at, ticket.created_at)

    def test_duration_measured_in_business_hours(self):
        ticket = self.create_ticket(self.employee, self.dept)
        # Cuma 17:00 -> Pazartesi 10:00 = 1s Cuma + 1s Pazartesi = 2 iş saati,
        # takvim saati olarak 65 saat. Ölçüm iş saatini vermeli.
        Ticket.objects.filter(pk=ticket.pk).update(
            created_at=FRI(17), first_response_at=NEXT_MON(10),
        )
        ticket.refresh_from_db()
        self.assertEqual(ticket.first_response_seconds, 7200)
        self.assertEqual(ticket.first_response_label, '2 saat')

    def test_breach_flagged_against_priority_target(self):
        ticket = self.create_ticket(self.employee, self.dept, priority=Priority.URGENT)
        # Acil hedefi 1 iş saati; Pazartesi 09:00 -> 11:00 bunu aşar.
        Ticket.objects.filter(pk=ticket.pk).update(
            created_at=MON(9), first_response_at=MON(11),
        )
        ticket.refresh_from_db()
        self.assertTrue(ticket.first_response_breached)

        Ticket.objects.filter(pk=ticket.pk).update(first_response_at=MON(9, 30))
        ticket.refresh_from_db()
        self.assertFalse(ticket.first_response_breached)

    def test_resolving_without_comment_stamps_first_response(self):
        ticket = self.create_ticket(self.employee, self.dept)
        ticket.take_into_process(self.agent)
        ticket.mark_resolved('Çözüldü')
        ticket.refresh_from_db()
        self.assertIsNotNone(ticket.first_response_at)
        self.assertEqual(ticket.first_response_at, ticket.resolved_at)

    def test_resolving_does_not_overwrite_existing_stamp(self):
        ticket = self.create_ticket(self.employee, self.dept)
        first = ticket.created_at + timedelta(minutes=10)
        ticket.mark_first_response(at=first)
        ticket.take_into_process(self.agent)
        ticket.mark_resolved('Çözüldü')
        ticket.refresh_from_db()
        self.assertEqual(ticket.first_response_at, first)

    def test_closed_unanswered_ticket_is_not_flagged(self):
        ticket = self.create_ticket(self.employee, self.dept)
        Ticket.objects.filter(pk=ticket.pk).update(
            created_at=MON(9), status=Status.CLOSED,
        )
        ticket.refresh_from_db()
        self.assertFalse(ticket.awaiting_first_response)
        self.assertFalse(ticket.first_response_breached)


class FormatDurationTests(SimpleTestCase):

    def test_formats(self):
        self.assertEqual(format_duration_short(0), '—')
        self.assertEqual(format_duration_short(30), '< 1 dk')
        self.assertEqual(format_duration_short(45 * 60), '45 dk')
        self.assertEqual(format_duration_short(2 * 3600), '2 saat')
        self.assertEqual(format_duration_short(2 * 3600 + 15 * 60), '2 saat 15 dk')
        self.assertEqual(format_duration_short(26 * 3600), '1 gün 2 saat')


class SlaWarningTests(TicketFactoryMixin, TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.dept = cls.create_department()
        cls.sender = cls.create_user('sender', Role.EMPLOYEE)
        cls.ticket = cls.create_ticket(cls.sender, cls.dept)
        Ticket.objects.update(created_at=timezone.now() - timedelta(days=30), sla_due_at=MON(1, 15))

    def test_retry_after_team_join(self):
        call_command('notify_sla_warnings')
        self.ticket.refresh_from_db()
        self.assertIsNone(self.ticket.sla_warning_sent_at)
        self.assertFalse(Notification.objects.exists())
        agent = self.create_user('agent', Role.AGENT, self.dept)
        call_command('notify_sla_warnings')
        call_command('notify_sla_warnings')
        self.ticket.refresh_from_db()
        self.assertIsNotNone(self.ticket.sla_warning_sent_at)
        self.assertEqual(Notification.objects.get().recipient, agent)

    def test_warning_due_time_crosses_local_midnight(self):
        self.create_user('agent', Role.AGENT, self.dept)
        call_command('notify_sla_warnings')
        self.assertIn('05.01.2026 01:15', Notification.objects.get().message)

    def test_inactive_assignee_uses_shared_team_query(self):
        agent = self.create_user('agent', Role.AGENT, self.dept)
        User.objects.filter(pk=agent.pk).update(is_active=False)
        manager = self.create_user('manager', Role.MANAGER, self.dept)
        self.create_ticket(self.sender, self.dept)
        self.create_ticket(self.sender, self.dept, assigned_to=agent)
        Ticket.objects.update(created_at=self.ticket.created_at - timedelta(days=30))
        # Savepoint, tickets, team, insert, update, release.
        with self.assertNumQueries(6):
            call_command('notify_sla_warnings')
        self.assertEqual(Notification.objects.filter(recipient=manager).count(), 3)
        self.assertFalse(Notification.objects.filter(recipient=agent).exists())

    def test_warning_insert_rolls_back_if_marking_fails(self):
        self.create_user('agent', Role.AGENT, self.dept)
        with patch('django.db.models.query.QuerySet.update', side_effect=DatabaseError):
            with self.assertRaises(DatabaseError):
                call_command('notify_sla_warnings')
        self.assertFalse(Notification.objects.exists())
        self.ticket.refresh_from_db()
        self.assertIsNone(self.ticket.sla_warning_sent_at)

    def test_notify_sla_warnings_locks_tickets_in_pk_order(self):
        from django.db import connection
        from django.test.utils import CaptureQueriesContext

        self.create_user('agent', Role.AGENT, self.dept)
        with (
            CaptureQueriesContext(connection) as queries,
            patch.object(
                TicketQuerySet, 'select_for_update', autospec=True, side_effect=TicketQuerySet.select_for_update,
            ) as lock,
        ):
            call_command('notify_sla_warnings')
        lock.assert_called_once()
        self.assertEqual(lock.call_args.kwargs, {'of': ('self',)})
        ticket_selects = [
            q['sql'] for q in queries
            if q['sql'].startswith('SELECT') and '"tickets_ticket"' in q['sql']
        ]
        self.assertTrue(
            any('ORDER BY "tickets_ticket"."id" ASC' in sql for sql in ticket_selects),
            f'Expected PK ordering in notify_sla_warnings query, got: {ticket_selects}',
        )
