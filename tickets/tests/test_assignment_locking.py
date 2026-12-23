import importlib
import threading
import time

from django.apps import apps
from django.contrib.messages import get_messages
from django.db import connection, transaction
from django.test import Client, TestCase, TransactionTestCase, skipUnlessDBFeature
from django.urls import reverse

from departments.models import Department
from identity.locking import lock_active_admins_and_target, lock_active_user
from identity.models import AuditLog, Role, User
from tickets.assignments import release_assigned_tickets
from tickets.models import Status, Ticket, TicketActionType, TicketHistory
from tickets.views import log_ticket_action

from .factories import TicketFactoryMixin


@skipUnlessDBFeature('has_select_for_update')
class AssignmentLockingTests(TicketFactoryMixin, TransactionTestCase):

    def setUp(self):
        self.dept = self.create_department('BT')
        self.admin = self.create_user('admin_user', Role.ADMIN)
        self.sender = self.create_user('calisan', Role.EMPLOYEE)
        self.agent = self.create_user('ajan', Role.AGENT, self.dept)

    def run_in_thread(self, func):
        """Run func on its own connection and return (thread, results)."""
        results = []

        def target():
            try:
                with connection.cursor() as cursor:
                    cursor.execute("SET lock_timeout = '5s'")
                results.append(func())
            except Exception as exc:
                results.append(exc)
            finally:
                connection.close()

        thread = threading.Thread(target=target)
        thread.start()
        return thread, results

    def post_while_agent_is_deactivated(self, client, url, data):
        """Send the request after the account is locked and before the change commits."""
        with transaction.atomic():
            lock_active_admins_and_target(self.agent.pk)
            thread, results = self.run_in_thread(lambda: client.post(url, data).status_code)
            time.sleep(0.5)
            self.assertEqual(results, [], 'the request did not wait for the account')
            User.objects.filter(pk=self.agent.pk).update(is_active=False)
            release_assigned_tickets([self.agent], actor=self.admin)
        thread.join(10)
        return results

    def test_ticket_history_can_be_written_while_the_actor_is_locked(self):
        ticket = self.create_ticket(self.sender, self.dept)

        def write_history():
            TicketHistory.objects.create(ticket=ticket, actor=self.agent, action='x')
            return 'saved'

        for lock in (
            lambda: lock_active_admins_and_target(self.agent.pk),
            lambda: lock_active_user(self.agent.pk),
        ):
            with transaction.atomic():
                lock()
                thread, results = self.run_in_thread(write_history)
                thread.join(3)
                self.assertEqual(results, ['saved'])

    def test_take_waits_for_a_running_deactivation(self):
        client = Client()
        client.force_login(self.agent)
        for name, data in (
            ('tickets:ticket_take', {}),
            ('tickets:ticket_change_status', {'status': Status.IN_PROGRESS}),
        ):
            with self.subTest(view=name):
                User.objects.filter(pk=self.agent.pk).update(is_active=True)
                ticket = self.create_ticket(self.sender, self.dept)
                url = reverse(name, args=[ticket.pk])
                self.assertEqual(self.post_while_agent_is_deactivated(client, url, data), [403])
                ticket.refresh_from_db()
                self.assertEqual((ticket.status, ticket.assigned_to_id), (Status.OPEN, None))

    def test_manual_assignment_waits_for_a_running_deactivation(self):
        ticket = self.create_ticket(self.sender, self.dept)
        client = Client()
        client.force_login(self.create_user('mudur', Role.MANAGER, self.dept))
        url = reverse('tickets:ticket_assign', args=[ticket.pk])
        results = self.post_while_agent_is_deactivated(client, url, {'personnel_id': self.agent.pk})
        self.assertEqual(results, [302])
        ticket.refresh_from_db()
        self.assertEqual((ticket.status, ticket.assigned_to_id), (Status.OPEN, None))

    def test_rejection_waits_for_a_running_deactivation(self):
        ticket = self.create_ticket(
            self.sender, self.dept, assigned_to=self.agent, status=Status.RESOLVED,
        )
        client = Client()
        client.force_login(self.sender)
        url = reverse('tickets:ticket_reject_resolution', args=[ticket.pk])
        self.assertEqual(self.post_while_agent_is_deactivated(client, url, {'reason': 'x'}), [302])
        ticket.refresh_from_db()
        self.assertEqual((ticket.status, ticket.assigned_to_id), (Status.OPEN, None))

    def test_auto_assignment_skips_an_account_that_is_being_changed(self):
        second = self.create_user('ajan2', Role.AGENT, self.dept)
        ticket = self.create_ticket(self.sender, self.dept)
        with transaction.atomic():
            lock_active_admins_and_target(self.agent.pk)
            thread, results = self.run_in_thread(ticket.auto_assign)
            thread.join(3)
            self.assertEqual(results, [second])

    def test_department_delete_waits_for_a_running_take_and_is_refused(self):
        ticket = self.create_ticket(self.sender, self.dept)
        client = Client()
        client.force_login(self.admin)
        url = reverse('departments:department_delete', args=[self.dept.pk])

        def delete_department():
            resp = client.post(url)
            return (
                resp.status_code,
                resp.headers.get('Location'),
                [m.message for m in get_messages(resp.wsgi_request)],
            )

        with transaction.atomic():
            agent = lock_active_user(self.agent.pk)
            locked_ticket = Ticket.objects.select_for_update(of=('self',)).get(pk=ticket.pk)
            locked_ticket.take_into_process(agent)
            thread, results = self.run_in_thread(delete_department)
            time.sleep(0.5)
            self.assertEqual(results, [], 'the deletion did not wait for the running ticket take')
            log_ticket_action(
                locked_ticket, agent, 'Taken', action_type=TicketActionType.TAKEN,
            )
        thread.join(10)

        self.assertEqual(len(results), 1)
        self.assertIsInstance(results[0], tuple)
        status_code, location, msgs = results[0]
        self.assertEqual(status_code, 302)
        self.assertEqual(location, url)
        self.assertEqual(len(msgs), 1)
        self.assertTrue(Department.objects.filter(pk=self.dept.pk).exists())
        ticket.refresh_from_db()
        self.assertEqual(
            (ticket.status, ticket.assigned_to_id, ticket.department_id),
            (Status.IN_PROGRESS, self.agent.pk, self.dept.pk),
        )
        self.agent.refresh_from_db()
        self.assertEqual(self.agent.department_id, self.dept.pk)
        self.assertFalse(
            AuditLog.objects.filter(category=AuditLog.Category.DEPARTMENT).exists()
        )


class OrphanedTicketMigrationTests(TicketFactoryMixin, TestCase):

    def test_only_tickets_without_a_working_assignee_are_reopened(self):
        dept = self.create_department('BT')
        sender = self.create_user('calisan', Role.EMPLOYEE)
        agent = self.create_user('ajan', Role.AGENT, dept)
        inactive = self.create_user('pasif', Role.AGENT, dept)
        inactive.is_active = False
        inactive.save(update_fields=['is_active'])

        def ticket(assignee, status=Status.IN_PROGRESS):
            return self.create_ticket(sender, dept, assigned_to=assignee, status=status)

        orphans = [ticket(None), ticket(inactive), ticket(sender)]
        kept = [ticket(agent), ticket(inactive, Status.RESOLVED), ticket(inactive, Status.CLOSED)]
        before = [(t.status, t.assigned_to_id) for t in kept]

        migration = importlib.import_module('tickets.migrations.0018_release_orphaned_tickets')
        migration.release_orphans(apps, None)

        for item in orphans:
            item.refresh_from_db()
            self.assertEqual((item.status, item.assigned_to_id), (Status.OPEN, None))
            self.assertEqual(item.history.get().action_type, TicketActionType.UNASSIGNED)
        for item in kept:
            item.refresh_from_db()
            self.assertFalse(item.history.exists())
        self.assertEqual([(t.status, t.assigned_to_id) for t in kept], before)
