from django.test import TestCase
from django.urls import reverse

from departments.models import Category, Department
from identity.models import Role, User
from tickets.models import Status, Ticket, TicketActionType, TicketHistory
from tickets.resolutions import user_resolution_stats


class UserResolutionStatsTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.dept = Department.objects.create(name='IT')
        cls.category = Category.objects.create(name='Network', department=cls.dept)
        cls.admin = User.objects.create_user(
            username='stats_admin', password='StrongPassword!23', role=Role.ADMIN,
        )
        cls.requester = User.objects.create_user(
            username='stats_emp', password='StrongPassword!23', role=Role.EMPLOYEE,
        )
        cls.agent_a = User.objects.create_user(
            username='stats_agent_a', password='StrongPassword!23',
            role=Role.AGENT, department=cls.dept,
        )
        cls.agent_b = User.objects.create_user(
            username='stats_agent_b', password='StrongPassword!23',
            role=Role.AGENT, department=cls.dept,
        )

    def _create_ticket(self, subject='Issue', status=Status.CLOSED, resolution_confirmed=True):
        return Ticket.objects.create(
            subject=subject,
            message='Details',
            sender=self.requester,
            department=self.dept,
            category=self.category,
            status=status,
            resolution_confirmed=resolution_confirmed,
        )

    # M1: Agent resolves, requester confirms -> total 1, successful 1
    def test_agent_resolves_requester_confirms(self):
        ticket = self._create_ticket()
        TicketHistory.objects.create(
            ticket=ticket, actor=self.agent_a, action='Resolved',
            action_type=TicketActionType.RESOLVED,
        )
        TicketHistory.objects.create(
            ticket=ticket, actor=self.requester, action='Confirmed',
            action_type=TicketActionType.RESOLUTION_CONFIRMED,
        )

        self.client.force_login(self.admin)
        resp = self.client.get(reverse('identity:user_detail', kwargs={'pk': self.agent_a.pk}))
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.context['solved_total_count'], 1)
        self.assertEqual(resp.context['solved_success_count'], 1)
        self.assertEqual(resp.context['solved_failure_count'], 0)
        self.assertEqual(resp.context['solved_success_rate'], 100.0)

    # M1: Reject then resolve by another agent -> agent B credited with success, agent A not successful
    def test_reject_then_resolve_by_another_agent(self):
        ticket = self._create_ticket()
        TicketHistory.objects.create(
            ticket=ticket, actor=self.agent_a, action='Resolved by A',
            action_type=TicketActionType.RESOLVED,
        )
        TicketHistory.objects.create(
            ticket=ticket, actor=self.requester, action='Rejected',
            action_type=TicketActionType.RESOLUTION_REJECTED,
        )
        TicketHistory.objects.create(
            ticket=ticket, actor=self.agent_b, action='Resolved by B',
            action_type=TicketActionType.RESOLVED,
        )
        TicketHistory.objects.create(
            ticket=ticket, actor=self.requester, action='Confirmed',
            action_type=TicketActionType.RESOLUTION_CONFIRMED,
        )

        solved_b, _ = user_resolution_stats(self.agent_b)
        self.assertEqual(len(solved_b), 1)
        self.assertTrue(solved_b[0]['is_success'])

        solved_a, _ = user_resolution_stats(self.agent_a)
        self.assertEqual(len(solved_a), 1)
        self.assertFalse(solved_a[0]['is_success'])

    # M1: Auto close credits the resolving agent
    def test_auto_close_credits_resolving_agent(self):
        ticket = self._create_ticket()
        TicketHistory.objects.create(
            ticket=ticket, actor=self.agent_a, action='Resolved',
            action_type=TicketActionType.RESOLVED,
        )
        TicketHistory.objects.create(
            ticket=ticket, actor=None, action='Auto closed',
            action_type=TicketActionType.AUTO_CLOSED,
        )

        solved, _ = user_resolution_stats(self.agent_a)
        self.assertEqual(len(solved), 1)
        self.assertTrue(solved[0]['is_success'])

    # M1: Escalation or reopen after resolution marks it unsuccessful
    def test_escalation_and_reopen_mark_resolution_unsuccessful(self):
        t_esc = self._create_ticket(subject='Escalated', status=Status.ESCALATED, resolution_confirmed=False)
        TicketHistory.objects.create(
            ticket=t_esc, actor=self.agent_a, action='Resolved',
            action_type=TicketActionType.RESOLVED,
        )
        TicketHistory.objects.create(
            ticket=t_esc, actor=self.requester, action='Escalated',
            action_type=TicketActionType.ESCALATED,
        )

        t_reopen = self._create_ticket(subject='Reopened', status=Status.IN_PROGRESS, resolution_confirmed=None)
        TicketHistory.objects.create(
            ticket=t_reopen, actor=self.agent_a, action='Resolved',
            action_type=TicketActionType.RESOLVED,
        )
        TicketHistory.objects.create(
            ticket=t_reopen, actor=self.requester, action='Confirmed',
            action_type=TicketActionType.RESOLUTION_CONFIRMED,
        )
        TicketHistory.objects.create(
            ticket=t_reopen, actor=self.admin, action='Reopened',
            action_type=TicketActionType.REOPENED,
        )

        solved, _ = user_resolution_stats(self.agent_a)
        self.assertEqual(len(solved), 2)
        self.assertTrue(all(not entry['is_success'] for entry in solved))

    # M1: Legacy CLOSED-only tickets and RESOLVED followed by CLOSED
    def test_legacy_closed_events_keep_counting(self):
        legacy_only = self._create_ticket(subject='Legacy Only')
        TicketHistory.objects.create(
            ticket=legacy_only, actor=self.agent_a, action='Closed',
            action_type=TicketActionType.CLOSED,
        )

        resolved_then_closed = self._create_ticket(subject='Resolved then closed')
        TicketHistory.objects.create(
            ticket=resolved_then_closed, actor=self.agent_a, action='Resolved',
            action_type=TicketActionType.RESOLVED,
        )
        TicketHistory.objects.create(
            ticket=resolved_then_closed, actor=self.admin, action='Closed',
            action_type=TicketActionType.CLOSED,
        )

        solved, _ = user_resolution_stats(self.agent_a)
        self.assertEqual(len(solved), 2)
        self.assertTrue(all(entry['is_success'] for entry in solved))

    # M1: Pending RESOLVED without follow-up is not counted as failed
    def test_pending_resolved_ticket_not_counted_as_failure(self):
        pending = self._create_ticket(
            subject='Pending confirmation', status=Status.RESOLVED, resolution_confirmed=None,
        )
        TicketHistory.objects.create(
            ticket=pending, actor=self.agent_a, action='Resolved',
            action_type=TicketActionType.RESOLVED,
        )

        solved, _ = user_resolution_stats(self.agent_a)
        self.assertEqual(solved, [])

    # M1: Constant number of queries regardless of ticket count
    def test_resolution_stats_query_count_is_constant(self):
        for i in range(5):
            ticket = self._create_ticket(subject=f'Batch {i}')
            TicketHistory.objects.create(
                ticket=ticket, actor=self.agent_a, action='Resolved',
                action_type=TicketActionType.RESOLVED,
            )
            TicketHistory.objects.create(
                ticket=ticket, actor=self.requester, action='Confirmed',
                action_type=TicketActionType.RESOLUTION_CONFIRMED,
            )

        with self.assertNumQueries(3):
            solved, _ = user_resolution_stats(self.agent_a)
        self.assertEqual(len(solved), 5)
        self.assertTrue(all(entry['is_success'] for entry in solved))
