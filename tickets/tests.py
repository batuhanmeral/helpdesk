from datetime import datetime, timedelta
from unittest.mock import patch
from urllib.parse import urlencode
from zoneinfo import ZoneInfo

from django.core.files.uploadedfile import SimpleUploadedFile
from django.core.management import call_command
from django.db import DatabaseError, transaction
from django.test import SimpleTestCase, TestCase, override_settings
from django.urls import reverse
from django.utils import timezone
from django.utils.html import escape

from departments.models import Category, Department
from identity.models import AuditLog, Role, User
from notifications.models import Notification
from tickets.models import (
    AUTO_CLOSE_DAYS, MAX_ACTIVE_TICKETS_PER_AGENT, MAX_REOPENS, CannedResponse, Priority, Status,
    Tag, Ticket, TicketActionType, TicketAttachment, TicketComment, TicketHistory, add_business_hours, business_seconds_between,
    format_duration_short,
)
from tickets.views import CannedResponseForm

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


class TicketFactoryMixin:

    @classmethod
    def create_department(cls, name='BT', **kwargs):
        return Department.objects.create(name=name, **kwargs)

    @classmethod
    def create_user(cls, username, role, department=None):
        return User.objects.create_user(
            username=username, password='x', role=role, department=department,
        )

    @classmethod
    def create_ticket(cls, sender, department=None, **kwargs):
        return Ticket.objects.create(
            subject='Test bileti', message='Açıklama',
            sender=sender, department=department, **kwargs
        )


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
        ticket.priority = Priority.URGENT
        ticket.save(update_fields=['priority'])
        ticket.refresh_from_db()
        self.assertLess(ticket.sla_due_at, old_due)

    def test_resolved_ticket_is_never_overdue(self):
        ticket = self.create_ticket(self.employee, self.dept)
        ticket.status = Status.RESOLVED
        ticket.sla_due_at = ticket.created_at - timedelta(hours=1)
        self.assertFalse(ticket.is_overdue)


class AutoAssignTests(TicketFactoryMixin, TestCase):

    @classmethod
    def setUpTestData(cls):
        cls.dept = cls.create_department()
        cls.employee = cls.create_user('calisan', Role.EMPLOYEE)
        cls.a1 = cls.create_user('ajan1', Role.AGENT, cls.dept)
        cls.a2 = cls.create_user('ajan2', Role.AGENT, cls.dept)
        cls.a3 = cls.create_user('ajan3', Role.AGENT, cls.dept)

    def give_active_tickets(self, agent, count):
        for _ in range(count):
            self.create_ticket(
                self.employee, self.dept,
                assigned_to=agent, status=Status.IN_PROGRESS,
            )

    def test_picks_least_loaded_agent(self):
        self.give_active_tickets(self.a1, 2)
        self.give_active_tickets(self.a3, 1)
        ticket = self.create_ticket(self.employee, self.dept)
        self.assertEqual(ticket.auto_assign(), self.a2)
        ticket.refresh_from_db()
        self.assertEqual(ticket.assigned_to, self.a2)
        self.assertEqual(ticket.status, Status.IN_PROGRESS)

    def test_round_robin_breaks_ties(self):
        self.dept.last_auto_assigned = self.a1
        self.dept.save(update_fields=['last_auto_assigned'])
        ticket = self.create_ticket(self.employee, self.dept)
        self.assertEqual(ticket.auto_assign(), self.a2)
        self.dept.refresh_from_db()
        self.assertEqual(self.dept.last_auto_assigned, self.a2)

    def test_round_robin_wraps_to_first_agent(self):
        self.dept.last_auto_assigned = self.a3
        self.dept.save(update_fields=['last_auto_assigned'])
        ticket = self.create_ticket(self.employee, self.dept)
        self.assertEqual(ticket.auto_assign(), self.a1)

    def test_respects_active_ticket_cap(self):
        for agent in (self.a1, self.a2, self.a3):
            self.give_active_tickets(agent, MAX_ACTIVE_TICKETS_PER_AGENT)
        ticket = self.create_ticket(self.employee, self.dept)
        self.assertIsNone(ticket.auto_assign())
        ticket.refresh_from_db()
        self.assertIsNone(ticket.assigned_to)
        self.assertEqual(ticket.status, Status.OPEN)

    def test_disabled_department_assigns_nobody(self):
        self.dept.auto_assign_enabled = False
        self.dept.save(update_fields=['auto_assign_enabled'])
        ticket = self.create_ticket(self.employee, self.dept)
        self.assertIsNone(ticket.auto_assign())

    def test_never_assigns_ticket_to_its_sender(self):
        dept = self.create_department('İK')
        agent = self.create_user('tek_ajan', Role.AGENT, dept)
        ticket = self.create_ticket(agent, dept)
        self.assertIsNone(ticket.auto_assign())


class TicketLifecycleTests(TicketFactoryMixin, TestCase):

    @classmethod
    def setUpTestData(cls):
        cls.dept = cls.create_department()
        cls.employee = cls.create_user('calisan', Role.EMPLOYEE)
        cls.agent = cls.create_user('ajan', Role.AGENT, cls.dept)

    def resolved_ticket(self):
        ticket = self.create_ticket(self.employee, self.dept)
        ticket.take_into_process(self.agent)
        ticket.mark_resolved('Çözüldü')
        return ticket

    def test_confirm_resolution_closes_ticket(self):
        ticket = self.resolved_ticket()
        ticket.confirm_resolution()
        self.assertEqual(ticket.status, Status.CLOSED)
        self.assertTrue(ticket.resolution_confirmed)
        self.assertIsNotNone(ticket.closed_at)

    def test_reject_resolution_requires_reason(self):
        ticket = self.resolved_ticket()
        with self.assertRaises(ValueError):
            ticket.reject_resolution('  ')

    def test_reject_resolution_reopens_until_limit(self):
        ticket = self.resolved_ticket()
        for expected_count in range(1, MAX_REOPENS + 1):
            self.assertTrue(ticket.reject_resolution('Olmadı'))
            self.assertEqual(ticket.reopen_count, expected_count)
            self.assertEqual(ticket.status, Status.IN_PROGRESS)
            ticket.mark_resolved('Tekrar çözüldü')

    def test_rejection_past_limit_escalates(self):
        ticket = self.resolved_ticket()
        for _ in range(MAX_REOPENS):
            ticket.reject_resolution('Olmadı')
            ticket.mark_resolved('Tekrar çözüldü')
        self.assertFalse(ticket.reject_resolution('Hâlâ olmadı'))
        self.assertEqual(ticket.status, Status.ESCALATED)
        self.assertIsNotNone(ticket.escalated_at)
        self.assertTrue(ticket.is_locked)

    def test_reopen_resets_resolution_state(self):
        ticket = self.resolved_ticket()
        ticket.confirm_resolution()
        ticket.reopen()
        self.assertEqual(ticket.status, Status.OPEN)
        self.assertIsNone(ticket.assigned_to)
        self.assertIsNone(ticket.closed_at)
        self.assertIsNone(ticket.resolved_at)
        self.assertEqual(ticket.reopen_count, 0)

    def test_csat_only_on_closed_tickets(self):
        ticket = self.resolved_ticket()
        with self.assertRaises(ValueError):
            ticket.set_csat(5)
        ticket.confirm_resolution()
        with self.assertRaises(ValueError):
            ticket.set_csat(6)
        ticket.set_csat(4)
        self.assertEqual(ticket.csat_rating, 4)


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


class InternalNoteTests(TicketFactoryMixin, TestCase):
    """Dahili notun asıl sözleşmesi: talep sahibi onu hiçbir koşulda görmez."""

    @classmethod
    def setUpTestData(cls):
        cls.dept = cls.create_department()
        cls.other_dept = cls.create_department('İK')
        cls.employee = cls.create_user('calisan', Role.EMPLOYEE)
        cls.agent = cls.create_user('ajan', Role.AGENT, cls.dept)
        cls.manager = cls.create_user('yonetici', Role.MANAGER, cls.dept)
        cls.other_agent = cls.create_user('ik_ajan', Role.AGENT, cls.other_dept)
        cls.admin = cls.create_user('admin', Role.ADMIN)

    def setUp(self):
        self.ticket = self.create_ticket(self.employee, self.dept)
        self.ticket.take_into_process(self.agent)

    def post_comment(self, user, **data):
        self.client.force_login(user)
        return self.client.post(
            reverse('tickets:ticket_add_comment', args=[self.ticket.pk]),
            data,
        )

    def detail_comments(self, user):
        self.client.force_login(user)
        response = self.client.get(
            reverse('tickets:ticket_detail', args=[self.ticket.pk])
        )
        self.assertEqual(response.status_code, 200)
        return list(response.context['comments'])

    def test_agent_can_post_internal_note(self):
        self.post_comment(self.agent, content='Gizli', is_internal='1')
        note = TicketComment.objects.get(ticket=self.ticket)
        self.assertTrue(note.is_internal)

    def test_employee_cannot_post_internal_note(self):
        response = self.post_comment(self.employee, content='Gizli', is_internal='1')
        self.assertEqual(response.status_code, 403)
        self.assertFalse(TicketComment.objects.exists())

    def test_requester_never_sees_internal_notes(self):
        self.post_comment(self.agent, content='Gizli', is_internal='1')
        self.post_comment(self.agent, content='Açık yanıt')
        visible = self.detail_comments(self.employee)
        self.assertEqual([c.content for c in visible], ['Açık yanıt'])

    def test_department_staff_and_admin_see_internal_notes(self):
        self.post_comment(self.agent, content='Gizli', is_internal='1')
        for user in (self.agent, self.manager, self.admin):
            with self.subTest(user=user.username):
                contents = [c.content for c in self.detail_comments(user)]
                self.assertIn('Gizli', contents)

    def test_staff_requester_does_not_see_notes_on_own_ticket(self):
        """Kendi departmanına bilet açan personel o bilette talep sahibidir."""
        ticket = self.create_ticket(self.agent, self.dept)
        TicketComment.objects.create(
            ticket=ticket, author=self.manager, content='Gizli', is_internal=True,
        )
        self.client.force_login(self.agent)
        response = self.client.get(reverse('tickets:ticket_detail', args=[ticket.pk]))
        self.assertEqual([c.content for c in response.context['comments']], [])
        self.assertFalse(response.context['can_post_internal'])

    def test_internal_note_does_not_notify_requester(self):
        from notifications.models import Notification
        self.post_comment(self.agent, content='Gizli', is_internal='1')
        self.assertFalse(
            Notification.objects.filter(recipient=self.employee).exists()
        )
        self.assertTrue(Notification.objects.filter(recipient=self.manager).exists())

    def test_internal_note_does_not_count_as_first_response(self):
        self.post_comment(self.agent, content='Gizli', is_internal='1')
        self.ticket.refresh_from_db()
        self.assertIsNone(self.ticket.first_response_at)

        self.post_comment(self.agent, content='Merhaba, bakıyorum.')
        self.ticket.refresh_from_db()
        self.assertIsNotNone(self.ticket.first_response_at)

    def test_requester_comment_does_not_count_as_first_response(self):
        self.post_comment(self.employee, content='Ek bilgi')
        self.ticket.refresh_from_db()
        self.assertIsNone(self.ticket.first_response_at)


class CannedResponseTests(TicketFactoryMixin, TestCase):

    @classmethod
    def setUpTestData(cls):
        cls.dept = cls.create_department()
        cls.other_dept = cls.create_department('İK')
        cls.employee = cls.create_user('calisan', Role.EMPLOYEE)
        cls.agent = cls.create_user('ajan', Role.AGENT, cls.dept)
        cls.manager = cls.create_user('yonetici', Role.MANAGER, cls.dept)
        cls.other_agent = cls.create_user('ik_ajan', Role.AGENT, cls.other_dept)
        cls.admin = cls.create_user('admin', Role.ADMIN)

        cls.global_cr = CannedResponse.objects.create(
            title='Genel karşılama', body='Merhaba {{talep_sahibi}}.',
        )
        cls.dept_cr = CannedResponse.objects.create(
            title='BT şifre', body='Şifreniz sıfırlandı.', department=cls.dept,
        )
        cls.other_cr = CannedResponse.objects.create(
            title='İK izin', body='İzin talebiniz alındı.', department=cls.other_dept,
        )
        cls.passive_cr = CannedResponse.objects.create(
            title='Eski metin', body='Kullanılmıyor.', department=cls.dept,
            is_active=False,
        )

    def test_manager_category_labels_use_one_query(self):
        for i in range(4):
            Category.objects.create(department=self.dept, name=f'Category {i}')
        form = CannedResponseForm(user=self.manager)
        with self.assertNumQueries(1):
            self.assertIn('Category 3', str(form['category']))

    def test_visible_to_scopes_by_department(self):
        visible = set(CannedResponse.objects.visible_to(self.agent))
        self.assertEqual(visible, {self.global_cr, self.dept_cr})

    def test_visible_to_excludes_passive(self):
        self.assertNotIn(
            self.passive_cr, CannedResponse.objects.visible_to(self.manager)
        )

    def test_admin_sees_all_active(self):
        visible = set(CannedResponse.objects.visible_to(self.admin))
        self.assertEqual(visible, {self.global_cr, self.dept_cr, self.other_cr})

    def test_employee_sees_none(self):
        self.assertFalse(CannedResponse.objects.visible_to(self.employee).exists())

    def test_editable_by_manager_limited_to_own_department(self):
        editable = set(CannedResponse.objects.editable_by(self.manager))
        self.assertEqual(editable, {self.dept_cr, self.passive_cr})

    def test_render_fills_placeholders(self):
        ticket = self.create_ticket(self.employee, self.dept)
        cr = CannedResponse.objects.create(
            title='Tam şablon',
            body='{{talep_sahibi}} / {{personel}} / {{bilet_kodu}} / '
                 '{{konu}} / {{departman}}',
        )
        rendered = cr.render_for(ticket, agent=self.agent)
        self.assertEqual(
            rendered,
            f'calisan / ajan / {ticket.code} / Test bileti / BT',
        )

    def test_detail_view_offers_only_visible_responses(self):
        ticket = self.create_ticket(self.employee, self.dept)
        self.client.force_login(self.agent)
        response = self.client.get(reverse('tickets:ticket_detail', args=[ticket.pk]))
        titles = {c['title'] for c in response.context['canned_responses']}
        self.assertEqual(titles, {'Genel karşılama', 'BT şifre'})

    def test_employee_gets_no_canned_responses(self):
        ticket = self.create_ticket(self.employee, self.dept)
        self.client.force_login(self.employee)
        response = self.client.get(reverse('tickets:ticket_detail', args=[ticket.pk]))
        self.assertIsNone(response.context.get('canned_responses'))

    def test_usage_counter_increments_on_comment(self):
        ticket = self.create_ticket(self.employee, self.dept)
        ticket.take_into_process(self.agent)
        self.client.force_login(self.agent)
        self.client.post(
            reverse('tickets:ticket_add_comment', args=[ticket.pk]),
            {'content': 'Şifreniz sıfırlandı.', 'canned_response': self.dept_cr.pk},
        )
        self.dept_cr.refresh_from_db()
        self.assertEqual(self.dept_cr.usage_count, 1)

    def test_usage_counter_ignores_inaccessible_response(self):
        ticket = self.create_ticket(self.employee, self.dept)
        ticket.take_into_process(self.agent)
        self.client.force_login(self.agent)
        self.client.post(
            reverse('tickets:ticket_add_comment', args=[ticket.pk]),
            {'content': 'Metin', 'canned_response': self.other_cr.pk},
        )
        self.other_cr.refresh_from_db()
        self.assertEqual(self.other_cr.usage_count, 0)

    def test_employee_cannot_reach_management_screen(self):
        self.client.force_login(self.employee)
        response = self.client.get(reverse('tickets:canned_response_list'))
        self.assertEqual(response.status_code, 403)

    def test_manager_cannot_edit_other_department_response(self):
        self.client.force_login(self.manager)
        response = self.client.get(
            reverse('tickets:canned_response_update', args=[self.other_cr.pk])
        )
        self.assertEqual(response.status_code, 404)

    def test_manager_cannot_create_for_other_department(self):
        self.client.force_login(self.manager)
        response = self.client.post(
            reverse('tickets:canned_response_create'),
            {
                'title': 'Sızan metin', 'body': 'Metin',
                'department': self.other_dept.pk, 'is_active': 'on',
            },
        )
        self.assertEqual(response.status_code, 200)  # form hatayla geri döner
        self.assertFalse(CannedResponse.objects.filter(title='Sızan metin').exists())

    def test_category_must_belong_to_selected_department(self):
        category = Category.objects.create(department=self.other_dept, name='İzin')
        self.client.force_login(self.admin)
        response = self.client.post(
            reverse('tickets:canned_response_create'),
            {
                'title': 'Uyumsuz', 'body': 'Metin',
                'department': self.dept.pk, 'category': category.pk,
                'is_active': 'on',
            },
        )
        self.assertEqual(response.status_code, 200)
        self.assertFalse(CannedResponse.objects.filter(title='Uyumsuz').exists())


@override_settings(STORAGES={
    'default': {'BACKEND': 'django.core.files.storage.InMemoryStorage'},
    'staticfiles': {'BACKEND': 'django.contrib.staticfiles.storage.StaticFilesStorage'},
})
class TicketOperationTests(TicketFactoryMixin, TestCase):

    @classmethod
    def setUpTestData(cls):
        cls.dept = cls.create_department()
        cls.other = cls.create_department('HR')
        cls.sender = cls.create_user('sender', Role.EMPLOYEE)
        cls.agent = cls.create_user('agent', Role.AGENT, cls.dept)
        cls.admin = cls.create_user('admin', Role.ADMIN)
        cls.form = {
            'subject': 'Printer', 'message': 'Paper jam',
            'department': cls.dept.pk, 'priority': Priority.NORMAL,
        }

    def post(self, user, route, ticket=None, **data):
        self.client.force_login(user)
        url = reverse('tickets:ticket_' + route, args=[ticket.pk] if ticket else [])
        return self.client.post(url, data, REMOTE_ADDR='192.0.2.1')

    def test_assigned_department_is_fixed(self):
        ticket = self.create_ticket(self.sender, self.dept, assigned_to=self.agent)
        self.client.force_login(self.admin)
        response = self.client.get(reverse('tickets:ticket_update', args=[ticket.pk]))
        self.assertTrue(response.context['form'].fields['department'].disabled)
        self.assertContains(response, 'transfer')
        response = self.post(self.admin, 'update', ticket, **{**self.form, 'department': self.other.pk})
        self.assertEqual(response.status_code, 302)
        ticket.refresh_from_db()
        self.assertEqual(ticket.department, self.dept)
        self.assertEqual(ticket.assigned_to, self.agent)
        self.assertEqual(ticket.subject, self.form['subject'])

    def test_department_required_on_create_and_update(self):
        ticket = self.create_ticket(self.sender, self.other)
        for action, instance in [('create', None), ('update', ticket)]:
            with self.subTest(action=action):
                response = self.post(self.sender, action, instance, **{**self.form, 'department': ''})
                self.assertContains(response, 'Bu alan zorunludur.')
                self.assertEqual(Ticket.objects.get().department, self.other)
                self.assertEqual(Ticket.objects.get().subject, ticket.subject)

    def test_edit_legacy_assignment_and_move_unassigned_ticket(self):
        for assignee, department in [(self.agent, None), (None, self.dept)]:
            ticket = self.create_ticket(self.sender, assigned_to=assignee)
            response = self.post(self.admin, 'update', ticket, **self.form)
            self.assertEqual(response.status_code, 302)
            ticket.refresh_from_db()
            self.assertEqual(ticket.subject, self.form['subject'])
            self.assertEqual(ticket.department, department)

    def test_category_must_match_effective_department(self):
        category = Category.objects.create(department=self.other, name='Hiring')
        ticket = self.create_ticket(self.sender, self.dept)
        legacy = self.create_ticket(self.sender, assigned_to=self.agent)
        for instance in [None, ticket, legacy]:
            with self.subTest(ticket=instance):
                action = 'update' if instance else 'create'
                response = self.post(self.admin, action, instance, **self.form, category=category.pk)
                self.assertContains(response, 'Seçilen kategori bu departmana ait değil.')
                self.assertEqual(Ticket.objects.count(), 2)
                self.assertFalse(Ticket.objects.filter(category=category).exists())
                self.assertFalse(Ticket.objects.filter(subject=self.form['subject']).exists())
                if instance:
                    self.assertEqual(Ticket.objects.get(pk=instance.pk).department_id, instance.department_id)

    def test_kanban_assignee_after_each_drop(self):
        ticket = self.create_ticket(self.sender, self.dept)
        self.client.force_login(self.agent)
        response = self.client.get(reverse('tickets:kanban'))
        self.assertContains(response, "card.dataset.assignedId = data.assigned_to_id ?? '';")
        for status in [Status.IN_PROGRESS, Status.RESOLVED]:
            response = self.post(self.agent, 'change_status', ticket, status=status, resolution_note='Fixed')
            self.assertEqual(response.json()['assigned_to_id'], self.agent.pk)
            ticket.refresh_from_db()
            self.assertEqual(ticket.status, status)
        Ticket.objects.filter(pk=ticket.pk).update(status=Status.CLOSED)
        response = self.post(self.admin, 'change_status', ticket, status=Status.OPEN)
        self.assertIsNone(response.json()['assigned_to_id'])
        ticket.refresh_from_db()
        self.assertIsNone(ticket.assigned_to_id)

    def test_list_keeps_filters_when_paging_and_sorting(self):
        for _ in range(21):
            self.create_ticket(self.sender, self.dept, reopen_count=1)
        self.client.force_login(self.admin)
        url = reverse('tickets:ticket_list')
        params = dict(q='Test bileti', awaiting_response='1', date_from='2020-01-01',
                      date_to='2099-01-01', reopened='1', sort='subject')
        for page, target in [(1, 2), (2, 1)]:
            response = self.client.get(url, {**params, 'page': page})
            link = escape(urlencode({**params, 'page': target}))
            self.assertContains(response, f'href="?{link}"', count=2)
            for key in ['date_from', 'date_to', 'reopened']:
                self.assertContains(response, f'<input type="hidden" name="{key}" value="{params[key]}">')
        response = self.client.get(url, {'sla_breach': '1'})
        self.assertContains(response, '<input type="hidden" name="sla_breach" value="1">')

    def test_fixed_department_keeps_selected_category(self):
        category = Category.objects.create(department=self.dept, name='Support')
        manager = self.create_user('manager', Role.MANAGER, self.dept)
        for user in [self.agent, manager]:
            self.client.force_login(user)
            response = self.client.get(reverse('tickets:ticket_list'), {'category': category.pk})
            self.assertContains(response, f"deptSelect ? deptSelect.value : '{self.dept.pk}'")
            self.assertContains(response, (
                f'<option value="{category.pk}" data-department="{self.dept.pk}" selected>'
                f'{self.dept.name} - {category.name}</option>'
            ), html=True)

    def pdf(self):
        return SimpleUploadedFile('file.pdf', b'%PDF-1.7')

    def test_invalid_ticket_upload_saves_nothing(self):
        ticket = self.create_ticket(self.sender)
        for action, instance in [('create', None), ('update', ticket)]:
            for files, error in [
                ([self.pdf(), SimpleUploadedFile('bad.html', b'bad')], 'desteklenmiyor'),
                ([SimpleUploadedFile('bad.pdf', b'bad')], 'uyuşmuyor'),
                ([self.pdf() for _ in range(6)], '5 dosya'),
            ]:
                with self.subTest(action=action, error=error):
                    response = self.post(self.sender, action, instance, **self.form, attachments=files)
                    self.assertContains(response, error)
                    self.assertEqual(Ticket.objects.count(), 1)
                    self.assertEqual(Ticket.objects.get().subject, ticket.subject)
                    self.assertFalse(TicketAttachment.objects.exists())
                    self.assertFalse(TicketHistory.objects.exists())
                    self.assertFalse(Notification.objects.exists())

    def test_five_valid_files_are_saved_intact(self):
        response = self.post(self.sender, 'create', **self.form, attachments=[self.pdf() for _ in range(5)])
        self.assertEqual(response.status_code, 302)
        self.assertEqual([a.file.read() for a in TicketAttachment.objects.all()], [b'%PDF-1.7'] * 5)

    def test_invalid_comment_upload_does_not_stamp_reply(self):
        ticket = self.create_ticket(self.sender, self.dept)
        with patch('tickets.validators.MAX_FILE_SIZE', 4):
            response = self.post(self.agent, 'add_comment', ticket, content='Reply', comment_attachment=self.pdf())
        self.assertEqual(response.status_code, 302)
        self.assertContains(self.client.get(response.url), 'sınırını aşıyor')
        self.assertFalse(ticket.comments.exists())
        self.assertFalse(Notification.objects.exists())
        ticket.refresh_from_db()
        self.assertIsNone(ticket.first_response_at)

    def test_multiple_comment_files_cannot_hide_invalid_upload(self):
        ticket = self.create_ticket(self.sender, self.dept)
        files = [SimpleUploadedFile('bad.html', b'bad'), self.pdf()]
        response = self.post(self.agent, 'add_comment', ticket, comment_attachment=files)
        self.assertEqual(response.status_code, 302)
        self.assertContains(self.client.get(response.url), 'tek dosya')
        self.assertFalse(ticket.comments.exists())
        ticket.refresh_from_db()
        self.assertIsNone(ticket.first_response_at)

    def test_admin_requester_cannot_read_or_write_notes(self):
        ticket = self.create_ticket(self.admin, self.dept)
        self.post(self.agent, 'add_comment', ticket, content='Private', is_internal='1')
        response = self.post(self.admin, 'add_comment', ticket, content='Hidden', is_internal='1')
        self.assertEqual(response.status_code, 403)
        self.assertEqual(ticket.comments.get().content, 'Private')
        response = self.client.get(reverse('tickets:ticket_detail', args=[ticket.pk]))
        self.assertNotContains(response, 'Private')
        self.assertFalse(response.context['comments'])
        self.assertFalse(response.context['can_post_internal'])
        self.assertEqual(response.context['internal_note_count'], 0)
        self.assertFalse(response.context['history'])
        self.assertFalse(Notification.objects.filter(recipient=self.admin).exists())
        self.assertFalse(AuditLog.objects.filter(ticket=ticket).exists())

    def test_missing_department_does_not_grant_staff_access(self):
        ticket = self.create_ticket(self.sender)
        before = Ticket.objects.values().get()
        attachment = TicketAttachment.objects.create(ticket=ticket, uploaded_by=self.sender, file=self.pdf())
        for role in (Role.MANAGER, Role.AGENT):
            user = self.create_user(role, role)
            own_upload = ticket.attachments.create(file=self.pdf(), uploaded_by=user)
            self.client.force_login(user)
            detail = self.client.get(reverse('tickets:ticket_detail', args=[ticket.pk]))
            self.assertEqual(detail.status_code, 404)
            self.assertEqual(Ticket.objects.values().get(), before)
            for action, target, data in [
                ('take', ticket, {}),
                ('transfer', ticket, {'department': self.dept.pk}),
                ('assign', ticket, {'personnel_id': self.agent.pk}),
                ('add_comment', ticket, {'content': 'Reply'}),
                ('change_status', ticket, {'status': Status.IN_PROGRESS}),
                ('attachment_delete', attachment, {}),
                ('attachment_delete', own_upload, {}),
                ('delete', ticket, {}),
                ('bulk_action', None, {'action': 'delete', 'ticket_ids': [ticket.pk]}),
            ]:
                with self.subTest(role=role, action=action):
                    response = self.post(user, action, target, **data)
                    self.assertEqual(response.status_code, 403)
                    self.assertEqual(Ticket.objects.values().get(), before)
                    self.assertTrue(ticket.attachments.filter(pk=attachment.pk).exists())
                    self.assertTrue(ticket.attachments.filter(pk=own_upload.pk).exists())
                    self.assertFalse(ticket.comments.exists())
                    self.assertFalse(AuditLog.objects.exists())

    def test_missing_department_blocks_reopen_and_stale_assignment(self):
        manager = self.create_user('manager', Role.MANAGER)
        ticket = self.create_ticket(self.sender, status=Status.ESCALATED)
        response = self.post(manager, 'reopen', ticket)
        self.assertEqual(response.status_code, 403)
        ticket.refresh_from_db()
        self.assertEqual(ticket.status, Status.ESCALATED)
        ticket.take_into_process(manager)
        for action in ('resolve', 'change_status'):
            response = self.post(manager, action, ticket, resolution_note='Done', status=Status.RESOLVED)
            self.assertEqual(response.status_code, 403)
            ticket.refresh_from_db()
            self.assertEqual(ticket.status, Status.IN_PROGRESS)

    def test_existing_assignment_and_upload_rights_after_department_change(self):
        ticket = self.create_ticket(self.sender, self.other, assigned_to=self.agent, status=Status.IN_PROGRESS)
        attachment = ticket.attachments.create(file=self.pdf(), uploaded_by=self.agent)
        self.assertEqual(self.post(self.agent, 'attachment_delete', attachment).status_code, 302)
        self.assertFalse(ticket.attachments.exists())
        self.assertEqual(self.post(self.agent, 'resolve', ticket, resolution_note='OK').status_code, 302)
        ticket.refresh_from_db()
        self.assertEqual(ticket.status, Status.RESOLVED)

    def test_departmentless_sender_and_admin_keep_access(self):
        manager = self.create_user('manager', Role.MANAGER)
        ticket = self.create_ticket(manager)
        for user in (manager, self.admin):
            self.assertEqual(self.post(user, 'add_comment', ticket, content='Hello').status_code, 302)
            response = self.client.get(reverse('tickets:ticket_detail', args=[ticket.pk]))
            self.assertContains(response, 'Hello')
            self.assertNotContains(response, reverse('tickets:ticket_take', args=[ticket.pk]))
            if user == manager:
                self.assertNotContains(response, reverse('tickets:ticket_transfer', args=[ticket.pk]))
        self.assertEqual(ticket.comments.count(), 2)

    def test_malformed_filters_are_ignored(self):
        ticket = self.create_ticket(self.sender, self.dept)
        self.client.force_login(self.admin)
        for view in ('audit_log', 'ticket_list'):
            for query in ({'date_from': 'bad', 'date_to': '2026-02-30'}, {'department': '²', 'actor': '²'},
                          {'tag': '²', 'assigned_to': '²', 'category': '²', 'sender': '²'}):
                with self.subTest(view=view, query=query):
                    response = self.client.get(reverse('tickets:' + view), query)
                    self.assertEqual(response.status_code, 200)
                    if view == 'ticket_list':
                        self.assertIn(ticket, response.context['tickets'])

    def test_invalid_post_ids_do_not_change_ticket(self):
        ticket = self.create_ticket(self.sender, self.dept)
        for action, target, data in [
            ('transfer', ticket, {'department': 'bad'}),
            ('transfer', ticket, {'department': self.other.pk, 'category': 'bad'}),
            ('bulk_action', None, {'action': 'delete', 'ticket_ids': [ticket.pk, 'bad']}),
        ]:
            with self.subTest(action=action, data=data):
                response = self.post(self.admin, action, target, **data)
                self.assertEqual(response.status_code, 302)
                ticket.refresh_from_db()
                self.assertEqual(ticket.department, self.dept)
                self.assertFalse(ticket.history.exists())
        ticket.status = Status.CLOSED
        ticket.save()
        response = self.post(self.sender, 'rate_csat', ticket, rating='²')
        self.assertEqual(response.status_code, 302)
        ticket.refresh_from_db()
        self.assertIsNone(ticket.csat_rating)

    def test_invalid_canned_id_does_not_break_locked_ticket_comments(self):
        for status in (Status.CLOSED, Status.ESCALATED):
            ticket = self.create_ticket(self.sender, self.dept, status=status)
            response = self.post(self.sender, 'add_comment', ticket, canned_response='²', comment_attachment=self.pdf())
            self.assertEqual(response.status_code, 302)
            self.assertEqual(ticket.comments.get().attachment.read(), b'%PDF-1.7')

    def test_create_notification_failure_rolls_back_auto_assignment(self):
        with patch.object(Notification.objects, 'create', side_effect=DatabaseError), self.assertRaises(DatabaseError):
            self.post(self.sender, 'create', **self.form)
        self.assertFalse(Ticket.objects.exists())
        self.assertFalse(TicketHistory.objects.exists())
        self.assertFalse(AuditLog.objects.exists())
        self.dept.refresh_from_db()
        self.assertIsNone(self.dept.last_auto_assigned_id)

    def test_failed_history_or_notification_restores_ticket(self):
        for action, user, status, manager, method, data in [
            ('take', self.agent, Status.OPEN, TicketHistory.objects, 'create', {}),
            ('update', self.sender, Status.OPEN, TicketHistory.objects, 'create', self.form),
            ('assign', self.admin, Status.OPEN, Notification.objects, 'create', {'personnel_id': self.agent.pk}),
            ('transfer', self.agent, Status.OPEN, Notification.objects, 'create', {'department': self.other.pk}),
            ('resolve', self.admin, Status.IN_PROGRESS, Notification.objects, 'create', {'resolution_note': 'OK'}),
            ('confirm_resolution', self.sender, Status.RESOLVED, Notification.objects, 'bulk_create', {}),
            ('reject_resolution', self.sender, Status.RESOLVED, Notification.objects, 'bulk_create', {'reason': 'No'}),
            ('reopen', self.admin, Status.CLOSED, Notification.objects, 'bulk_create', {}),
            ('rate_csat', self.sender, Status.CLOSED, TicketHistory.objects, 'create', {'rating': 4}),
            ('change_status', self.agent, Status.OPEN, TicketHistory.objects, 'create', {'status': Status.IN_PROGRESS}),
            ('add_comment', self.agent, Status.OPEN, Notification.objects, 'create', {'content': 'Reply'}),
        ]:
            with self.subTest(action=action):
                ticket = self.create_ticket(self.sender, self.dept, status=status)
                row = Ticket.objects.filter(pk=ticket.pk).values()
                before = row.get()
                with patch.object(manager, method, side_effect=DatabaseError), self.assertRaises(DatabaseError):
                    self.post(user, action, ticket, **data)
                self.assertEqual(row.get(), before)
                self.assertFalse(ticket.history.exists())
                self.assertFalse(ticket.comments.exists())
                self.assertFalse(ticket.audit_logs.exists())

    def test_single_and_bulk_resolution_timestamps(self):
        now = timezone.now()
        for first in (None, now - timedelta(hours=1)):
            single, bulk = [
                self.create_ticket(self.sender, self.dept, status=Status.IN_PROGRESS, first_response_at=first)
                for _ in range(2)
            ]
            with patch('django.utils.timezone.now', return_value=now):
                self.post(self.admin, 'resolve', single, resolution_note='Done')
                self.post(self.admin, 'bulk_action', action='resolve', ticket_ids=[bulk.pk])
            for ticket in (single, bulk):
                with self.subTest(ticket=ticket.pk, first=first):
                    ticket.refresh_from_db()
                    self.assertEqual(ticket.status, Status.RESOLVED)
                    self.assertEqual(ticket.resolved_at, now)
                    self.assertEqual(ticket.first_response_at, first or now)
                    self.assertEqual(ticket.updated_at, now)

    def test_reopen_starts_new_rating_cycle(self):
        other = self.create_user('other', Role.AGENT, self.dept)
        for bulk in (False, True):
            with self.subTest(bulk=bulk):
                ticket = self.create_ticket(self.sender, self.dept, assigned_to=self.agent, status=Status.CLOSED)
                self.post(self.sender, 'rate_csat', ticket, rating=5)
                ticket.refresh_from_db()
                self.assertEqual(ticket.csat_rating, 5)
                rated_at = ticket.updated_at
                if bulk:
                    self.post(self.admin, 'bulk_action', action='reopen', ticket_ids=[ticket.pk])
                else:
                    self.post(self.admin, 'reopen', ticket)
                ticket.refresh_from_db()
                self.assertGreater(ticket.updated_at, rated_at)
                self.post(other, 'take', ticket)
                ticket.refresh_from_db()
                self.assertEqual(ticket.assigned_to, other)
                self.assertIsNone(ticket.csat_rating)
                self.post(other, 'resolve', ticket, resolution_note='Done')
                self.post(self.sender, 'confirm_resolution', ticket)
                self.post(self.sender, 'rate_csat', ticket, rating=3)
                ticket.refresh_from_db()
                self.assertEqual(ticket.csat_rating, 3)
                ratings = TicketHistory.objects.filter(ticket=ticket, action_type=TicketActionType.CSAT_RATED)
                self.assertEqual(ratings.count(), 2)
                self.assertTrue(ratings.filter(action__contains='5/5').exists())

    def test_ticket_transitions_lock_only_the_ticket(self):
        ticket = self.create_ticket(self.sender, self.dept)
        for user, route, data in [
            (self.agent, 'take', {}),
            (self.admin, 'assign', {}),
            (self.agent, 'change_status', {'status': Status.IN_PROGRESS}),
            (self.agent, 'resolve', {'resolution_note': 'Done'}),
            (self.sender, 'reject_resolution', {'reason': 'Retry'}),
            (self.agent, 'resolve', {'resolution_note': 'Fixed'}),
            (self.sender, 'confirm_resolution', {}),
            (self.sender, 'rate_csat', {'rating': 5}),
            (self.admin, 'reopen', {}),
            (self.agent, 'take', {}),
            (self.agent, 'transfer', {'department': self.other.pk}),
        ]:
            with self.subTest(route=route), patch.object(
                Ticket.objects, 'select_for_update', wraps=Ticket.objects.select_for_update,
            ) as lock:
                response = self.post(user, route, ticket, **data)
                self.assertEqual(response.status_code, 200 if route == 'change_status' else 302)
                lock.assert_called_once_with(of=('self',))

    def test_auto_close_rechecks_candidates_under_lock(self):
        old = timezone.now() - timedelta(days=AUTO_CLOSE_DAYS + 1)
        rejected, recent, eligible = [
            self.create_ticket(self.sender, self.dept, status=Status.RESOLVED, resolved_at=old)
            for _ in range(3)
        ]

        def start_transaction():
            if command_db.atomic.call_count == 1:
                rejected.reject_resolution('Retry')
                recent.mark_resolved()
            return transaction.atomic()

        with patch('tickets.management.commands.auto_close_resolved.transaction') as command_db:
            command_db.atomic.side_effect = start_transaction
            call_command('auto_close_resolved', verbosity=0)
        rejected.refresh_from_db()
        recent.refresh_from_db()
        eligible.refresh_from_db()
        self.assertEqual(rejected.status, Status.IN_PROGRESS)
        self.assertIsNone(rejected.closed_at)
        self.assertEqual(recent.status, Status.RESOLVED)
        self.assertIsNone(recent.closed_at)
        self.assertEqual(eligible.status, Status.CLOSED)
        self.assertEqual(TicketHistory.objects.get().ticket, eligible)
        self.assertEqual(Notification.objects.get().ticket, eligible)

    def test_bulk_failure_rolls_back_all_tickets(self):
        for action, status in [('resolve', Status.IN_PROGRESS), ('reopen', Status.CLOSED),
                               ('priority:URGENT', Status.OPEN), ('delete', Status.OPEN)]:
            with self.subTest(action=action):
                ids = [self.create_ticket(self.sender, self.dept, status=status).pk for _ in range(2)]
                rows = Ticket.objects.filter(pk__in=ids).order_by('pk').values()
                before = list(rows)
                with patch.object(AuditLog.objects, 'create', side_effect=[None, DatabaseError]), self.assertRaises(DatabaseError):
                    self.post(self.admin, 'bulk_action', action=action, ticket_ids=ids)
                self.assertEqual(list(rows.all()), before)
                self.assertFalse(TicketHistory.objects.exists())
                self.assertFalse(Notification.objects.exists())

    def test_user_audit_has_ip_but_auto_assignment_does_not(self):
        self.post(self.sender, 'create', **self.form)
        ticket = Ticket.objects.get()
        self.assertEqual(ticket.audit_logs.get(actor=self.sender).ip_address, '192.0.2.1')
        self.assertIsNone(ticket.audit_logs.get(actor=None).ip_address)
        self.post(self.agent, 'change_status', ticket, status=Status.RESOLVED, resolution_note='Done')
        self.post(self.sender, 'confirm_resolution', ticket)
        self.post(self.sender, 'rate_csat', ticket, rating=5)
        self.assertEqual(ticket.audit_logs.filter(ip_address='192.0.2.1').count(), 4)

    def test_assignment_and_lifecycle_audits_have_ip(self):
        ticket = self.create_ticket(self.sender, self.dept)
        for index, (user, route, data) in enumerate([
            (self.sender, 'update', self.form),
            (self.admin, 'assign', {'personnel_id': self.agent.pk}),
            (self.admin, 'assign', {}),
            (self.agent, 'take', {}),
            (self.agent, 'resolve', {'resolution_note': 'Done'}),
            (self.sender, 'reject_resolution', {'reason': 'Retry'}),
            (self.agent, 'transfer', {'department': self.other.pk}),
        ], start=1):
            with self.subTest(route=route):
                response = self.post(user, route, ticket, **data)
                self.assertEqual(response.status_code, 302)
                self.assertEqual(ticket.audit_logs.filter(ip_address='192.0.2.1').count(), index)

    def test_bulk_priority_and_deadline_use_one_write(self):
        ticket = self.create_ticket(self.sender, self.dept)
        with patch.object(Ticket.objects, 'bulk_update', wraps=Ticket.objects.bulk_update) as update:
            self.post(self.admin, 'bulk_action', action='priority:URGENT', ticket_ids=[ticket.pk])
        update.assert_called_once()
        self.assertCountEqual(update.call_args.args[1], ['priority', 'sla_due_at'])

    def test_bulk_audit_and_priority_deadline(self):
        ticket = self.create_ticket(self.sender, self.dept, status=Status.IN_PROGRESS)
        for action in ('priority:URGENT', 'resolve', 'reopen'):
            if action == 'reopen':
                ticket.confirm_resolution()
            response = self.post(self.admin, 'bulk_action', action=action, ticket_ids=[ticket.pk])
            self.assertEqual(response.status_code, 302)
            ticket.refresh_from_db()
            entry = ticket.audit_logs.first()
            self.assertEqual(entry.actor, self.admin)
            self.assertEqual(entry.ip_address, '192.0.2.1')
            self.assertIn(ticket.code, entry.target_repr)
            if action == 'priority:URGENT':
                self.assertEqual(ticket.priority, Priority.URGENT)
                self.assertEqual(ticket.sla_due_at, add_business_hours(ticket.created_at, 4))
        self.assertEqual(ticket.audit_logs.count(), 3)
        self.assertEqual(ticket.status, Status.OPEN)

    def test_delete_audit_survives_and_files_wait_for_commit(self):
        for action in ('attachment_delete', 'delete', 'bulk_action'):
            with self.subTest(action=action):
                ticket = self.create_ticket(self.sender, self.dept)
                attachment = ticket.attachments.create(file=self.pdf(), uploaded_by=self.sender)
                comment = ticket.comments.create(author=self.sender, attachment=self.pdf())
                file, note = attachment.file, comment.attachment
                with self.captureOnCommitCallbacks(execute=True):
                    if action == 'bulk_action':
                        response = self.post(self.admin, action, action='delete', ticket_ids=[ticket.pk])
                    else:
                        response = self.post(self.admin, action, attachment if action == 'attachment_delete' else ticket)
                    self.assertEqual(response.status_code, 302)
                    self.assertTrue(file.storage.exists(file.name))
                    self.assertTrue(note.storage.exists(note.name))
                self.assertFalse(file.storage.exists(file.name))
                self.assertEqual(note.storage.exists(note.name), action == 'attachment_delete')
                entry = AuditLog.objects.get(action__contains=ticket.code)
                self.assertIn(ticket.subject, entry.action)
                self.assertEqual(entry.ip_address, '192.0.2.1')
                self.assertEqual(entry.ticket_id, ticket.pk if action == 'attachment_delete' else None)

    def test_delete_failure_rolls_back_audit(self):
        ticket = self.create_ticket(self.sender)
        attachment = ticket.attachments.create(file=self.pdf(), uploaded_by=self.sender)
        for action, target in [('attachment_delete', attachment), ('delete', ticket)]:
            with self.subTest(action=action):
                with patch.object(type(target), 'delete', side_effect=DatabaseError), self.assertRaises(DatabaseError):
                    self.post(self.admin, action, target)
                self.assertTrue(ticket.attachments.exists())
                self.assertFalse(AuditLog.objects.exists())

    def test_delete_rollback_keeps_files(self):
        ticket = self.create_ticket(self.sender)
        file = ticket.attachments.create(file=self.pdf(), uploaded_by=self.sender).file
        note = ticket.comments.create(author=self.sender, attachment=self.pdf()).attachment
        with self.captureOnCommitCallbacks(execute=True):
            with transaction.atomic():
                self.post(self.admin, 'delete', ticket)
                self.assertFalse(Ticket.objects.exists())
                transaction.set_rollback(True)
        self.assertTrue(ticket.attachments.exists())
        self.assertTrue(ticket.comments.exists())
        self.assertTrue(file.storage.exists(file.name))
        self.assertTrue(note.storage.exists(note.name))
        self.assertFalse(AuditLog.objects.exists())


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


@override_settings(STORAGES={
    'default': {'BACKEND': 'django.core.files.storage.InMemoryStorage'},
    'staticfiles': {'BACKEND': 'django.contrib.staticfiles.storage.StaticFilesStorage'},
})
class TicketAttachmentDownloadTests(TicketFactoryMixin, TestCase):

    @classmethod
    def setUpTestData(cls):
        cls.dept = cls.create_department()
        cls.other_dept = cls.create_department('HR')
        cls.requester = cls.create_user('requester', Role.EMPLOYEE)
        cls.other_employee = cls.create_user('other_emp', Role.EMPLOYEE)
        cls.dept_agent = cls.create_user('dept_agent', Role.AGENT, cls.dept)
        cls.dept_manager = cls.create_user('dept_manager', Role.MANAGER, cls.dept)
        cls.foreign_agent = cls.create_user('foreign_agent', Role.AGENT, cls.other_dept)
        cls.deptless_agent = cls.create_user('deptless_agent', Role.AGENT)
        cls.admin = cls.create_user('admin_dl', Role.ADMIN)

    def make_pdf(self, name='report.pdf', content=b'%PDF-1.7 test'):
        return SimpleUploadedFile(name, content)

    def assert_download_ok(self, response, expected_bytes, expected_filename):
        self.assertEqual(response.status_code, 200)
        self.assertEqual(b''.join(response.streaming_content), expected_bytes)
        self.assertEqual(response.headers['X-Content-Type-Options'], 'nosniff')
        disposition = response.headers['Content-Disposition']
        self.assertTrue(disposition.startswith('attachment;'))
        self.assertIn(expected_filename, disposition)

    def test_ticket_and_public_comment_attachment_access_by_role(self):
        ticket = self.create_ticket(self.requester, self.dept)
        att = TicketAttachment.objects.create(
            ticket=ticket, uploaded_by=self.requester,
            file=self.make_pdf('invoice.pdf', b'%PDF-1.7 invoice'),
        )
        comment = TicketComment.objects.create(
            ticket=ticket, author=self.dept_agent, content='See file',
            attachment=self.make_pdf('reply.pdf', b'%PDF-1.7 reply'),
        )
        targets = [
            (
                reverse('tickets:ticket_attachment_download', args=[att.pk]),
                b'%PDF-1.7 invoice',
                att.filename,
                TicketAttachment,
                att.pk,
            ),
            (
                reverse('tickets:comment_attachment_download', args=[comment.pk]),
                b'%PDF-1.7 reply',
                comment.filename,
                TicketComment,
                comment.pk,
            ),
        ]

        for url, payload, filename, model, pk in targets:
            # Anonymous gets login redirect.
            self.client.logout()
            anon_resp = self.client.get(url)
            self.assertEqual(anon_resp.status_code, 302)
            self.assertIn(reverse('identity:login'), anon_resp['Location'])

            for user in (self.requester, self.dept_agent, self.dept_manager, self.admin):
                with self.subTest(url=url, allowed=user.username):
                    self.client.force_login(user)
                    self.assert_download_ok(self.client.get(url), payload, filename)

            before = model.objects.filter(pk=pk).values().get()
            for user in (self.foreign_agent, self.deptless_agent, self.other_employee):
                with self.subTest(url=url, denied=user.username):
                    self.client.force_login(user)
                    resp = self.client.get(url)
                    self.assertEqual(resp.status_code, 404)
                    self.assertEqual(model.objects.filter(pk=pk).values().get(), before)

    def test_departmentless_agent_denied_on_departmentless_ticket(self):
        ticket = self.create_ticket(self.requester, department=None)
        att = TicketAttachment.objects.create(
            ticket=ticket, uploaded_by=self.requester, file=self.make_pdf('nod.pdf'),
        )
        comment = TicketComment.objects.create(
            ticket=ticket, author=self.requester, content='Note',
            attachment=self.make_pdf('nod_c.pdf'),
        )
        self.client.force_login(self.deptless_agent)
        att_before = TicketAttachment.objects.filter(pk=att.pk).values().get()
        comment_before = TicketComment.objects.filter(pk=comment.pk).values().get()

        self.assertEqual(
            self.client.get(reverse('tickets:ticket_attachment_download', args=[att.pk])).status_code,
            404,
        )
        self.assertEqual(
            self.client.get(reverse('tickets:comment_attachment_download', args=[comment.pk])).status_code,
            404,
        )
        self.assertEqual(TicketAttachment.objects.filter(pk=att.pk).values().get(), att_before)
        self.assertEqual(TicketComment.objects.filter(pk=comment.pk).values().get(), comment_before)

    def test_internal_note_attachment_access(self):
        ticket = self.create_ticket(self.requester, self.dept)
        internal_comment = TicketComment.objects.create(
            ticket=ticket, author=self.dept_agent, content='Secret',
            is_internal=True,
            attachment=self.make_pdf('secret.pdf', b'%PDF-1.7 secret'),
        )
        url = reverse('tickets:comment_attachment_download', args=[internal_comment.pk])
        before = TicketComment.objects.filter(pk=internal_comment.pk).values().get()

        for user in (self.dept_agent, self.dept_manager, self.admin):
            with self.subTest(allowed=user.username):
                self.client.force_login(user)
                self.assert_download_ok(
                    self.client.get(url), b'%PDF-1.7 secret', internal_comment.filename,
                )

        for user in (self.requester, self.foreign_agent, self.deptless_agent, self.other_employee):
            with self.subTest(denied=user.username):
                self.client.force_login(user)
                resp = self.client.get(url)
                self.assertEqual(resp.status_code, 404)
                self.assertEqual(TicketComment.objects.filter(pk=internal_comment.pk).values().get(), before)

    def test_admin_requester_cannot_download_internal_note_attachment(self):
        ticket = self.create_ticket(self.admin, self.dept)
        internal_comment = TicketComment.objects.create(
            ticket=ticket, author=self.dept_agent, content='Internal for admin ticket',
            is_internal=True,
            attachment=self.make_pdf('admin_secret.pdf', b'%PDF-1.7 hidden'),
        )
        url = reverse('tickets:comment_attachment_download', args=[internal_comment.pk])
        before = TicketComment.objects.filter(pk=internal_comment.pk).values().get()

        self.client.force_login(self.admin)
        self.assertEqual(self.client.get(url).status_code, 404)
        self.assertEqual(TicketComment.objects.filter(pk=internal_comment.pk).values().get(), before)

        self.client.force_login(self.dept_agent)
        self.assert_download_ok(
            self.client.get(url), b'%PDF-1.7 hidden', internal_comment.filename,
        )

    def test_missing_file_on_storage_and_empty_comment_attachment_return_404(self):
        ticket = self.create_ticket(self.requester, self.dept)
        att = TicketAttachment.objects.create(
            ticket=ticket, uploaded_by=self.requester, file=self.make_pdf('gone.pdf'),
        )
        comment = TicketComment.objects.create(
            ticket=ticket, author=self.requester, content='Has file',
            attachment=self.make_pdf('gone_c.pdf'),
        )
        plain_comment = TicketComment.objects.create(
            ticket=ticket, author=self.requester, content='No file',
        )

        att.file.storage.delete(att.file.name)
        comment.attachment.storage.delete(comment.attachment.name)

        self.client.force_login(self.requester)
        for url in (
            reverse('tickets:ticket_attachment_download', args=[att.pk]),
            reverse('tickets:comment_attachment_download', args=[comment.pk]),
            reverse('tickets:comment_attachment_download', args=[plain_comment.pk]),
        ):
            with self.subTest(url=url):
                self.assertEqual(self.client.get(url).status_code, 404)

    def test_download_views_reject_post(self):
        ticket = self.create_ticket(self.requester, self.dept)
        att = TicketAttachment.objects.create(
            ticket=ticket, uploaded_by=self.requester, file=self.make_pdf('a.pdf'),
        )
        comment = TicketComment.objects.create(
            ticket=ticket, author=self.requester, attachment=self.make_pdf('c.pdf'),
        )
        self.client.force_login(self.requester)
        self.assertEqual(
            self.client.post(reverse('tickets:ticket_attachment_download', args=[att.pk])).status_code,
            405,
        )
        self.assertEqual(
            self.client.post(reverse('tickets:comment_attachment_download', args=[comment.pk])).status_code,
            405,
        )

    def test_detail_and_edit_pages_contain_no_media_links(self):
        ticket = self.create_ticket(self.requester, self.dept)
        att = TicketAttachment.objects.create(
            ticket=ticket, uploaded_by=self.requester, file=self.make_pdf('doc.pdf'),
        )
        public_comment = TicketComment.objects.create(
            ticket=ticket, author=self.dept_agent, content='Public',
            attachment=self.make_pdf('pub.pdf'),
        )
        internal_comment = TicketComment.objects.create(
            ticket=ticket, author=self.dept_agent, content='Internal',
            is_internal=True,
            attachment=self.make_pdf('priv.pdf'),
        )
        att_url = reverse('tickets:ticket_attachment_download', args=[att.pk])
        pub_url = reverse('tickets:comment_attachment_download', args=[public_comment.pk])
        priv_url = reverse('tickets:comment_attachment_download', args=[internal_comment.pk])

        for user, sees_internal in ((self.requester, False), (self.dept_agent, True)):
            with self.subTest(user=user.username):
                self.client.force_login(user)
                resp = self.client.get(reverse('tickets:ticket_detail', args=[ticket.pk]))
                self.assertEqual(resp.status_code, 200)
                self.assertContains(resp, att_url)
                self.assertContains(resp, pub_url)
                if sees_internal:
                    self.assertContains(resp, priv_url)
                else:
                    self.assertNotContains(resp, priv_url)
                self.assertNotContains(resp, '/media/')

        self.client.force_login(self.requester)
        edit_resp = self.client.get(reverse('tickets:ticket_update', args=[ticket.pk]))
        self.assertEqual(edit_resp.status_code, 200)
        self.assertContains(edit_resp, att_url)
        self.assertNotContains(edit_resp, '/media/')


class DepartmentlessScopeAndFormStateTests(TicketFactoryMixin, TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.dept = Department.objects.create(name='Destek')
        cls.other_dept = Department.objects.create(name='Finans')
        cls.cat = Category.objects.create(name='Donanim', department=cls.dept)
        cls.other_cat = Category.objects.create(name='Fatura', department=cls.other_dept)
        cls.tag1 = Tag.objects.create(name='AcilEtiket', color='#dc3545')
        cls.tag2 = Tag.objects.create(name='DonanimEtiket', color='#0d6efd')
        cls.tag3 = Tag.objects.create(name='DigerEtiket', color='#198754')

        cls.deptless_emp = cls.create_user('dl_emp', Role.EMPLOYEE, None)
        cls.deptless_agent = cls.create_user('dl_agent', Role.AGENT, None)
        cls.deptless_other_agent = cls.create_user('dl_other_agent', Role.AGENT, None)
        cls.deptless_manager = cls.create_user('dl_manager', Role.MANAGER, None)
        cls.dept_agent = cls.create_user('d_agent', Role.AGENT, cls.dept)
        cls.dept_manager = cls.create_user('d_manager', Role.MANAGER, cls.dept)

    def test_for_department_helper_returns_none_for_null_and_filters_for_valid_dept(self):
        t_none = self.create_ticket(self.deptless_emp, department=None)
        t_dept = self.create_ticket(self.deptless_emp, department=self.dept)
        self.create_ticket(self.deptless_emp, department=self.other_dept)

        self.assertEqual(list(Ticket.objects.for_department(None)), [])
        self.assertEqual(list(Ticket.objects.for_department(self.dept)), [t_dept])
        self.assertEqual(list(Ticket.objects.for_department(self.dept.pk)), [t_dept])
        self.assertNotIn(t_none, Ticket.objects.for_department(None))

    def test_dashboard_hides_departmentless_tickets_and_personnel_from_departmentless_staff(self):
        other_open = self.create_ticket(
            self.deptless_emp, department=None, status=Status.OPEN,
        )
        other_in_prog = self.create_ticket(
            self.deptless_emp, department=None, status=Status.IN_PROGRESS,
            assigned_to=self.deptless_other_agent,
        )
        own_assigned = self.create_ticket(
            self.deptless_emp, department=self.dept, status=Status.IN_PROGRESS,
            assigned_to=self.deptless_agent,
        )
        own_history = self.create_ticket(
            self.deptless_agent, department=self.dept, status=Status.CLOSED,
        )

        # Departmentless agent sees 0 department tickets, but keeps own assigned and history.
        self.client.force_login(self.deptless_agent)
        agent_resp = self.client.get(reverse('home'))
        self.assertEqual(agent_resp.status_code, 200)
        self.assertEqual(agent_resp.context['dept_open'], 0)
        self.assertEqual(agent_resp.context['dept_in_progress'], 0)
        self.assertEqual(list(agent_resp.context['waiting_tickets']), [])
        self.assertNotIn(other_open, list(agent_resp.context['waiting_tickets']))
        self.assertEqual(list(agent_resp.context['my_assigned']), [own_assigned])
        self.assertEqual(list(agent_resp.context['my_history']), [own_history])

        # Departmentless manager sees 0 department tickets and empty personnel_load.
        self.client.force_login(self.deptless_manager)
        mgr_resp = self.client.get(reverse('home'))
        self.assertEqual(mgr_resp.status_code, 200)
        self.assertEqual(mgr_resp.context['dept_total'], 0)
        self.assertEqual(mgr_resp.context['dept_open'], 0)
        self.assertEqual(mgr_resp.context['dept_in_progress'], 0)
        self.assertEqual(list(mgr_resp.context['recent_tickets']), [])
        self.assertEqual(list(mgr_resp.context['personnel_load']), [])
        self.assertNotIn(other_in_prog, list(mgr_resp.context['recent_tickets']))

        # Staff with a department still see their department tickets and personnel_load.
        dept_open = self.create_ticket(self.deptless_emp, department=self.dept, status=Status.OPEN)
        self.client.force_login(self.dept_manager)
        dept_mgr_resp = self.client.get(reverse('home'))
        self.assertEqual(dept_mgr_resp.status_code, 200)
        self.assertIn(dept_open, list(dept_mgr_resp.context['recent_tickets']))
        self.assertIn(self.dept_agent, list(dept_mgr_resp.context['personnel_load']))

    def test_ticket_list_and_kanban_scope_departmentless_staff_and_filter_lists(self):
        foreign_deptless = self.create_ticket(
            self.deptless_emp, department=None, status=Status.OPEN,
        )
        own_agent_ticket = self.create_ticket(
            self.deptless_agent, department=self.dept, status=Status.OPEN,
        )
        own_mgr_ticket = self.create_ticket(
            self.deptless_manager, department=self.dept, status=Status.OPEN,
        )

        for staff, own_ticket in (
            (self.deptless_agent, own_agent_ticket),
            (self.deptless_manager, own_mgr_ticket),
        ):
            with self.subTest(user=staff.username):
                self.client.force_login(staff)
                list_resp = self.client.get(reverse('tickets:ticket_list'))
                self.assertEqual(list_resp.status_code, 200)
                tickets = list(list_resp.context['tickets'])
                self.assertEqual(tickets, [own_ticket])
                self.assertNotIn(foreign_deptless, tickets)
                self.assertEqual(list(list_resp.context['categories']), [])
                self.assertEqual(list(list_resp.context['filter_users']), [])
                self.assertEqual(list(list_resp.context['assignee_users']), [])

                kanban_resp = self.client.get(reverse('tickets:kanban'))
                self.assertEqual(kanban_resp.status_code, 200)
                open_cards = list(kanban_resp.context['open_tickets'])
                self.assertEqual(open_cards, [own_ticket])
                self.assertNotIn(foreign_deptless, open_cards)

    def _checkbox_tag_html(self, html, tag):
        import re
        match = re.search(rf'<input[^>]*id="tag_{tag.pk}"[^>]*>', html, re.DOTALL)
        self.assertIsNotNone(match, f'Checkbox for tag {tag.pk} not found')
        return match.group(0)

    def _select_option_html(self, html, select_id, value):
        import re
        sel_match = re.search(
            rf'<select[^>]*id="{select_id}"[^>]*>(.*?)</select>', html, re.DOTALL,
        )
        self.assertIsNotNone(sel_match, f'Select {select_id} not found')
        opt_match = re.search(
            rf'<option[^>]*value="{re.escape(str(value))}"[^>]*>', sel_match.group(1), re.DOTALL,
        )
        self.assertIsNotNone(opt_match, f'Option {value} in {select_id} not found')
        return opt_match.group(0)

    def test_ticket_create_form_preserves_tags_and_selects_after_error(self):
        self.client.force_login(self.deptless_emp)
        resp = self.client.post(reverse('tickets:ticket_create'), {
            'subject': '',  # triggers validation error
            'message': 'Detayli mesaj',
            'department': str(self.dept.pk),
            'category': str(self.cat.pk),
            'priority': Priority.HIGH,
            'tags': [str(self.tag1.pk), str(self.tag2.pk)],
        })
        self.assertEqual(resp.status_code, 200)
        html = resp.content.decode('utf-8')

        self.assertIn('checked', self._checkbox_tag_html(html, self.tag1))
        self.assertIn('checked', self._checkbox_tag_html(html, self.tag2))
        self.assertNotIn('checked', self._checkbox_tag_html(html, self.tag3))
        self.assertIn('selected', self._select_option_html(html, 'id_department', self.dept.pk))
        self.assertIn('selected', self._select_option_html(html, 'id_category', self.cat.pk))
        self.assertIn('selected', self._select_option_html(html, 'id_priority', Priority.HIGH))

    def test_ticket_update_form_preserves_tags_and_selects_unbound_and_bound(self):
        ticket = self.create_ticket(
            self.deptless_emp, department=self.dept, status=Status.OPEN,
            category=self.cat, priority=Priority.URGENT,
        )
        ticket.tags.set([self.tag1])
        self.client.force_login(self.deptless_emp)
        url = reverse('tickets:ticket_update', args=[ticket.pk])

        # Unbound GET shows existing tags and selects.
        get_resp = self.client.get(url)
        self.assertEqual(get_resp.status_code, 200)
        get_html = get_resp.content.decode('utf-8')
        self.assertIn('checked', self._checkbox_tag_html(get_html, self.tag1))
        self.assertNotIn('checked', self._checkbox_tag_html(get_html, self.tag2))
        self.assertIn('selected', self._select_option_html(get_html, 'id_department', self.dept.pk))
        self.assertIn('selected', self._select_option_html(get_html, 'id_category', self.cat.pk))
        self.assertIn('selected', self._select_option_html(get_html, 'id_priority', Priority.URGENT))

        # Bound POST with error preserves newly selected tags and selects.
        err_resp = self.client.post(url, {
            'subject': '',  # triggers validation error
            'message': 'Guncel mesaj',
            'department': str(self.dept.pk),
            'category': str(self.cat.pk),
            'priority': Priority.LOW,
            'tags': [str(self.tag1.pk), str(self.tag2.pk)],
        })
        self.assertEqual(err_resp.status_code, 200)
        err_html = err_resp.content.decode('utf-8')
        self.assertIn('checked', self._checkbox_tag_html(err_html, self.tag1))
        self.assertIn('checked', self._checkbox_tag_html(err_html, self.tag2))
        self.assertNotIn('checked', self._checkbox_tag_html(err_html, self.tag3))
        self.assertIn('selected', self._select_option_html(err_html, 'id_department', self.dept.pk))
        self.assertIn('selected', self._select_option_html(err_html, 'id_category', self.cat.pk))
        self.assertIn('selected', self._select_option_html(err_html, 'id_priority', Priority.LOW))

        # Bound POST with error where user unchecked all tags keeps them unchecked.
        clear_resp = self.client.post(url, {
            'subject': '',
            'message': 'Guncel mesaj',
            'department': str(self.dept.pk),
            'category': str(self.cat.pk),
            'priority': Priority.LOW,
        })
        self.assertEqual(clear_resp.status_code, 200)
        clear_html = clear_resp.content.decode('utf-8')
        self.assertNotIn('checked', self._checkbox_tag_html(clear_html, self.tag1))
        self.assertNotIn('checked', self._checkbox_tag_html(clear_html, self.tag2))
