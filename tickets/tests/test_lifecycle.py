from django.test import TestCase

from identity.models import Role
from tickets.models import MAX_ACTIVE_TICKETS_PER_AGENT, MAX_REOPENS, Status

from .factories import TicketFactoryMixin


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
