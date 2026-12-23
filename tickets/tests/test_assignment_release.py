from datetime import timedelta
from unittest.mock import patch

from django.contrib.messages import get_messages
from django.db import DatabaseError
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from identity.models import Role, User
from notifications.models import Notification
from tickets.models import Status, TicketActionType, TicketHistory

from .factories import TicketFactoryMixin


class DemotedResolvePermissionTests(TicketFactoryMixin, TestCase):

    @classmethod
    def setUpTestData(cls):
        cls.dept = cls.create_department('BT')
        cls.other_dept = cls.create_department('IK')
        cls.sender = cls.create_user('talep_sahibi', Role.EMPLOYEE)
        cls.agent = cls.create_user('ajan', Role.AGENT, cls.dept)
        cls.admin = cls.create_user('yonetici_admin', Role.ADMIN)

    def test_demoted_assignee_gets_403_from_both_resolve_paths(self):
        demoted = self.create_user('dusurulen', Role.EMPLOYEE, self.dept)
        ticket = self.create_ticket(
            self.sender, self.dept, assigned_to=demoted, status=Status.IN_PROGRESS,
        )

        self.client.force_login(demoted)
        resolve_resp = self.client.post(
            reverse('tickets:ticket_resolve', args=[ticket.pk]),
            {'resolution_note': 'Cozuldu'},
        )
        self.assertEqual(resolve_resp.status_code, 403)

        kanban_resp = self.client.post(
            reverse('tickets:ticket_change_status', args=[ticket.pk]),
            {'status': Status.RESOLVED, 'resolution_note': 'Cozuldu'},
        )
        self.assertEqual(kanban_resp.status_code, 403)
        self.assertFalse(kanban_resp.json()['ok'])

        ticket.refresh_from_db()
        self.assertEqual(ticket.status, Status.IN_PROGRESS)
        self.assertEqual(ticket.assigned_to, demoted)
        self.assertEqual(ticket.resolution_note, '')
        self.assertIsNone(ticket.resolved_at)
        self.assertFalse(ticket.history.exists())

    def test_staff_moved_to_another_department_can_still_resolve_assigned_ticket(self):
        moved_agent = self.create_user('tasinan_ajan', Role.AGENT, self.other_dept)
        ticket = self.create_ticket(
            self.sender, self.dept, assigned_to=moved_agent, status=Status.IN_PROGRESS,
        )

        self.client.force_login(moved_agent)
        resp = self.client.post(
            reverse('tickets:ticket_resolve', args=[ticket.pk]),
            {'resolution_note': 'Diger departmandan cozuldu'},
        )
        self.assertEqual(resp.status_code, 302)
        ticket.refresh_from_db()
        self.assertEqual(ticket.status, Status.RESOLVED)


class AssignmentReleaseTests(TicketFactoryMixin, TestCase):

    @classmethod
    def setUpTestData(cls):
        cls.dept = cls.create_department('BT')
        cls.other_dept = cls.create_department('Finans')
        cls.admin = cls.create_user('admin_user', Role.ADMIN)
        cls.sender = cls.create_user('calisan', Role.EMPLOYEE)
        cls.colleague = cls.create_user('diger_ajan', Role.AGENT, cls.dept)
        cls.dept_manager = cls.create_user('dept_mudur', Role.MANAGER, cls.dept)
        cls.inactive_colleague = cls.create_user('pasif_ajan', Role.AGENT, cls.dept)
        cls.inactive_colleague.is_active = False
        cls.inactive_colleague.save(update_fields=['is_active'])
        cls.other_agent = cls.create_user('finans_ajan', Role.AGENT, cls.other_dept)

    def _create_in_progress_ticket(self, assignee, department=None):
        return self.create_ticket(
            self.sender,
            department or self.dept,
            assigned_to=assignee,
            status=Status.IN_PROGRESS,
        )

    def _assert_released_and_takeable(self, ticket, *, expected_actor, excluded_user_id):
        ticket.refresh_from_db()
        self.assertEqual(ticket.status, Status.OPEN)
        self.assertIsNone(ticket.assigned_to_id)

        history = ticket.history.get()
        self.assertEqual(history.action_type, TicketActionType.UNASSIGNED)
        self.assertEqual(history.actor_id, expected_actor.pk if expected_actor else None)
        self.assertTrue(history.action)

        notified_ids = set(
            Notification.objects
            .filter(ticket=ticket)
            .values_list('recipient_id', flat=True)
        )
        self.assertEqual(notified_ids, {self.colleague.pk, self.dept_manager.pk})
        self.assertNotIn(excluded_user_id, notified_ids)
        self.assertNotIn(self.inactive_colleague.pk, notified_ids)
        self.assertNotIn(self.other_agent.pk, notified_ids)

        self.client.force_login(self.colleague)
        take_resp = self.client.post(reverse('tickets:ticket_take', args=[ticket.pk]))
        self.assertEqual(take_resp.status_code, 302)
        ticket.refresh_from_db()
        self.assertEqual(ticket.status, Status.IN_PROGRESS)
        self.assertEqual(ticket.assigned_to, self.colleague)

    def test_user_delete_releases_in_progress_tickets(self):
        target = self.create_user('silinecek', Role.AGENT, self.dept)
        target_pk = target.pk
        ticket = self._create_in_progress_ticket(target)

        self.client.force_login(self.admin)
        resp = self.client.post(reverse('identity:user_delete', args=[target_pk]))
        self.assertEqual(resp.status_code, 302)
        self.assertFalse(User.objects.filter(pk=target_pk).exists())
        self._assert_released_and_takeable(
            ticket, expected_actor=self.admin, excluded_user_id=target_pk,
        )

    def test_user_deactivate_releases_in_progress_tickets(self):
        target = self.create_user('deaktif_edilecek', Role.AGENT, self.dept)
        ticket = self._create_in_progress_ticket(target)

        self.client.force_login(self.admin)
        resp = self.client.post(reverse('identity:user_deactivate', args=[target.pk]))
        self.assertEqual(resp.status_code, 302)
        target.refresh_from_db()
        self.assertFalse(target.is_active)
        self._assert_released_and_takeable(
            ticket, expected_actor=self.admin, excluded_user_id=target.pk,
        )

    def test_user_bulk_deactivate_releases_in_progress_tickets(self):
        target1 = self.create_user('toplu1', Role.AGENT, self.dept)
        target2 = self.create_user('toplu2', Role.AGENT, self.dept)
        ticket1 = self._create_in_progress_ticket(target1)
        ticket2 = self._create_in_progress_ticket(target2)

        self.client.force_login(self.admin)
        resp = self.client.post(
            reverse('identity:user_bulk_action'),
            {'action': 'deactivate', 'user_ids': [target1.pk, target2.pk]},
        )
        self.assertEqual(resp.status_code, 302)
        for ticket, target in ((ticket1, target1), (ticket2, target2)):
            target.refresh_from_db()
            self.assertFalse(target.is_active)
            self._assert_released_and_takeable(
                ticket, expected_actor=self.admin, excluded_user_id=target.pk,
            )

    def test_profile_delete_releases_in_progress_tickets(self):
        target = self.create_user('kendi_kapatan', Role.AGENT, self.dept)
        ticket = self._create_in_progress_ticket(target)

        self.client.force_login(target)
        resp = self.client.post(reverse('identity:profile_delete'), {'password': 'x'})
        self.assertEqual(resp.status_code, 302)
        target.refresh_from_db()
        self.assertFalse(target.is_active)
        self._assert_released_and_takeable(
            ticket, expected_actor=target, excluded_user_id=target.pk,
        )

    def test_user_update_deactivation_releases_in_progress_tickets(self):
        target = self.create_user('form_deaktif', Role.AGENT, self.dept)
        ticket = self._create_in_progress_ticket(target)

        self.client.force_login(self.admin)
        resp = self.client.post(
            reverse('identity:user_update', args=[target.pk]),
            {
                'username': target.username,
                'first_name': '',
                'last_name': '',
                'email': '',
                'phone': '',
                'role': Role.AGENT,
                'department': self.dept.pk,
                'is_active': '',
            },
        )
        self.assertEqual(resp.status_code, 302)
        target.refresh_from_db()
        self.assertFalse(target.is_active)
        self._assert_released_and_takeable(
            ticket, expected_actor=self.admin, excluded_user_id=target.pk,
        )

    def test_user_update_demotion_to_employee_releases_in_progress_tickets(self):
        target = self.create_user('form_demote', Role.AGENT, self.dept)
        ticket = self._create_in_progress_ticket(target)

        self.client.force_login(self.admin)
        resp = self.client.post(
            reverse('identity:user_update', args=[target.pk]),
            {
                'username': target.username,
                'first_name': '',
                'last_name': '',
                'email': '',
                'phone': '',
                'role': Role.EMPLOYEE,
                'department': self.dept.pk,
                'is_active': 'on',
            },
        )
        self.assertEqual(resp.status_code, 302)
        target.refresh_from_db()
        self.assertEqual(target.role, Role.EMPLOYEE)
        self._assert_released_and_takeable(
            ticket, expected_actor=self.admin, excluded_user_id=target.pk,
        )

    def test_department_change_member_role_to_employee_releases_in_progress_tickets(self):
        target = self.create_user('dept_demote', Role.AGENT, self.dept)
        ticket = self._create_in_progress_ticket(target)

        self.client.force_login(self.dept_manager)
        resp = self.client.post(
            reverse('departments:department_change_member_role', args=[self.dept.pk, target.pk]),
            {'role': Role.EMPLOYEE},
        )
        self.assertEqual(resp.status_code, 302)
        target.refresh_from_db()
        self.assertEqual(target.role, Role.EMPLOYEE)
        self._assert_released_and_takeable(
            ticket, expected_actor=self.dept_manager, excluded_user_id=target.pk,
        )

    def test_resolved_and_closed_tickets_are_not_touched_by_release(self):
        target = self.create_user('karisik_durum', Role.AGENT, self.dept)
        in_progress = self._create_in_progress_ticket(target)
        resolved = self.create_ticket(
            self.sender, self.dept, assigned_to=target, status=Status.RESOLVED,
        )
        closed = self.create_ticket(
            self.sender, self.dept, assigned_to=target, status=Status.CLOSED,
        )

        self.client.force_login(self.admin)
        resp = self.client.post(reverse('identity:user_deactivate', args=[target.pk]))
        self.assertEqual(resp.status_code, 302)

        in_progress.refresh_from_db()
        resolved.refresh_from_db()
        closed.refresh_from_db()

        self.assertEqual(in_progress.status, Status.OPEN)
        self.assertIsNone(in_progress.assigned_to_id)
        self.assertEqual(resolved.status, Status.RESOLVED)
        self.assertEqual(resolved.assigned_to, target)
        self.assertEqual(closed.status, Status.CLOSED)
        self.assertEqual(closed.assigned_to, target)
        self.assertFalse(resolved.history.exists())
        self.assertFalse(closed.history.exists())

    def test_no_release_on_department_change_or_staff_role_change(self):
        target = self.create_user('rol_ve_dept', Role.AGENT, self.dept)
        ticket = self._create_in_progress_ticket(target)

        self.client.force_login(self.admin)
        # Department change keeps assignment.
        resp = self.client.post(
            reverse('identity:user_update', args=[target.pk]),
            {
                'username': target.username,
                'first_name': '',
                'last_name': '',
                'email': '',
                'phone': '',
                'role': Role.AGENT,
                'department': self.other_dept.pk,
                'is_active': 'on',
            },
        )
        self.assertEqual(resp.status_code, 302)
        ticket.refresh_from_db()
        self.assertEqual(ticket.status, Status.IN_PROGRESS)
        self.assertEqual(ticket.assigned_to, target)

        # Role changes to MANAGER, ADMIN, AGENT keep assignment.
        for new_role in (Role.MANAGER, Role.ADMIN, Role.AGENT):
            with self.subTest(new_role=new_role):
                resp = self.client.post(
                    reverse('identity:user_update', args=[target.pk]),
                    {
                        'username': target.username,
                        'first_name': '',
                        'last_name': '',
                        'email': '',
                        'phone': '',
                        'role': new_role,
                        'department': self.other_dept.pk,
                        'is_active': 'on',
                    },
                )
                self.assertEqual(resp.status_code, 302)
                ticket.refresh_from_db()
                self.assertEqual(ticket.status, Status.IN_PROGRESS)
                self.assertEqual(ticket.assigned_to, target)

        # Department member role promotion to MANAGER also keeps assignment.
        member = self.create_user('terfi_ajan', Role.AGENT, self.dept)
        member_ticket = self._create_in_progress_ticket(member)
        resp = self.client.post(
            reverse('departments:department_change_member_role', args=[self.dept.pk, member.pk]),
            {'role': Role.MANAGER},
        )
        self.assertEqual(resp.status_code, 302)
        member_ticket.refresh_from_db()
        self.assertEqual(member_ticket.status, Status.IN_PROGRESS)
        self.assertEqual(member_ticket.assigned_to, member)

    def test_release_rolls_back_when_later_write_fails(self):
        target = self.create_user('rollback_ajan', Role.AGENT, self.dept)
        ticket = self._create_in_progress_ticket(target)

        self.client.force_login(self.admin)
        with (
            patch.object(Notification.objects, 'bulk_create', side_effect=DatabaseError),
            self.assertRaises(DatabaseError),
        ):
            self.client.post(reverse('identity:user_deactivate', args=[target.pk]))

        target.refresh_from_db()
        ticket.refresh_from_db()
        self.assertTrue(target.is_active)
        self.assertEqual(ticket.status, Status.IN_PROGRESS)
        self.assertEqual(ticket.assigned_to, target)
        self.assertFalse(TicketHistory.objects.filter(ticket=ticket).exists())
        self.assertFalse(Notification.objects.filter(ticket=ticket).exists())

    def test_user_delete_rolls_back_ticket_release_when_delete_fails(self):
        target = self.create_user('silme_hata', Role.AGENT, self.dept)
        ticket = self._create_in_progress_ticket(target)

        self.client.force_login(self.admin)
        with (
            patch.object(User, 'delete', side_effect=DatabaseError),
            self.assertRaises(DatabaseError),
        ):
            self.client.post(reverse('identity:user_delete', args=[target.pk]))

        ticket.refresh_from_db()
        self.assertTrue(User.objects.filter(pk=target.pk).exists())
        self.assertEqual(ticket.status, Status.IN_PROGRESS)
        self.assertEqual(ticket.assigned_to, target)
        self.assertFalse(TicketHistory.objects.filter(ticket=ticket).exists())
        self.assertFalse(Notification.objects.filter(ticket=ticket).exists())


class RejectResolutionAssigneeTests(TicketFactoryMixin, TestCase):

    @classmethod
    def setUpTestData(cls):
        cls.dept = cls.create_department('BT')
        cls.sender = cls.create_user('talepci', Role.EMPLOYEE)
        cls.colleague = cls.create_user('ekip_ajani', Role.AGENT, cls.dept)

    def _resolved_ticket(self, assignee):
        ticket = self.create_ticket(self.sender, self.dept)
        ticket.take_into_process(assignee)
        ticket.mark_resolved('Cozuldu')
        return ticket

    def test_reject_resolution_returns_to_open_when_assignee_deleted(self):
        assignee = self.create_user('silinen_cozen', Role.AGENT, self.dept)
        ticket = self._resolved_ticket(assignee)
        assignee.delete()
        ticket.refresh_from_db()

        self.client.force_login(self.sender)
        resp = self.client.post(
            reverse('tickets:ticket_reject_resolution', args=[ticket.pk]),
            {'reason': 'Sorun devam ediyor'},
        )
        self.assertEqual(resp.status_code, 302)
        ticket.refresh_from_db()
        self.assertEqual(ticket.status, Status.OPEN)
        self.assertIsNone(ticket.assigned_to_id)
        self.assertEqual(ticket.reopen_count, 1)
        self.assertFalse(ticket.resolution_confirmed)
        self.assertIsNone(ticket.resolved_at)

        flash = [m.message for m in get_messages(resp.wsgi_request)]
        self.assertTrue(any('atama bekliyor' in m for m in flash))
        notif = Notification.objects.get(ticket=ticket, recipient=self.colleague)
        self.assertIn('açık duruma alındı', notif.message)
        history_types = list(
            ticket.history.order_by('created_at', 'pk').values_list('action_type', flat=True)
        )
        self.assertEqual(
            history_types,
            [TicketActionType.RESOLUTION_REJECTED, TicketActionType.UNASSIGNED],
        )

    def test_reject_resolution_returns_to_open_when_assignee_inactive(self):
        assignee = self.create_user('pasif_cozen', Role.AGENT, self.dept)
        ticket = self._resolved_ticket(assignee)
        assignee.is_active = False
        assignee.save(update_fields=['is_active'])

        self.assertTrue(ticket.reject_resolution('Hala bozuk'))
        ticket.refresh_from_db()
        self.assertEqual(ticket.status, Status.OPEN)
        self.assertIsNone(ticket.assigned_to_id)
        self.assertEqual(ticket.reopen_count, 1)

    def test_reject_resolution_returns_to_open_when_assignee_demoted(self):
        assignee = self.create_user('dusen_cozen', Role.AGENT, self.dept)
        ticket = self._resolved_ticket(assignee)
        assignee.role = Role.EMPLOYEE
        assignee.save(update_fields=['role'])

        self.assertTrue(ticket.reject_resolution('Tekrar oldu'))
        ticket.refresh_from_db()
        self.assertEqual(ticket.status, Status.OPEN)
        self.assertIsNone(ticket.assigned_to_id)
        self.assertEqual(ticket.reopen_count, 1)

    def test_reject_resolution_with_valid_assignee_returns_to_in_progress(self):
        for role in (Role.AGENT, Role.MANAGER, Role.ADMIN):
            with self.subTest(role=role):
                assignee = self.create_user(f'gecerli_{role.lower()}', role, self.dept)
                ticket = self._resolved_ticket(assignee)

                self.client.force_login(self.sender)
                resp = self.client.post(
                    reverse('tickets:ticket_reject_resolution', args=[ticket.pk]),
                    {'reason': 'Tekrar kontrol edin'},
                )
                self.assertEqual(resp.status_code, 302)
                ticket.refresh_from_db()
                self.assertEqual(ticket.status, Status.IN_PROGRESS)
                self.assertEqual(ticket.assigned_to, assignee)
                self.assertEqual(ticket.reopen_count, 1)

                flash = [m.message for m in get_messages(resp.wsgi_request)]
                self.assertTrue(any('yeniden işleme alındı' in m for m in flash))
                history_types = list(
                    ticket.history.order_by('created_at', 'pk').values_list('action_type', flat=True)
                )
                self.assertEqual(history_types, [TicketActionType.RESOLUTION_REJECTED])

    def test_reject_resolution_returns_to_open_when_staff_and_ticket_have_no_department(self):
        for role in (Role.AGENT, Role.MANAGER):
            with self.subTest(role=role):
                temp_dept = self.create_department(f'Silinecek_{role}')
                assignee = self.create_user(f'deptsiz_{role.lower()}', role, temp_dept)
                ticket = self.create_ticket(self.sender, temp_dept)
                ticket.take_into_process(assignee)
                ticket.mark_resolved('Cozuldu')

                temp_dept.delete()
                ticket.refresh_from_db()
                assignee.refresh_from_db()
                self.assertIsNone(ticket.department_id)
                self.assertIsNone(assignee.department_id)

                self.client.force_login(self.sender)
                resp = self.client.post(
                    reverse('tickets:ticket_reject_resolution', args=[ticket.pk]),
                    {'reason': 'Sorun devam ediyor'},
                )
                self.assertEqual(resp.status_code, 302)
                ticket.refresh_from_db()
                self.assertEqual(ticket.status, Status.OPEN)
                self.assertIsNone(ticket.assigned_to_id)
                self.assertEqual(ticket.reopen_count, 1)
                self.assertFalse(ticket.resolution_confirmed)
                self.assertIsNone(ticket.resolved_at)

                flash = [m.message for m in get_messages(resp.wsgi_request)]
                self.assertTrue(any('atama bekliyor' in m for m in flash))
                history_types = list(
                    ticket.history.order_by('created_at', 'pk').values_list('action_type', flat=True)
                )
                self.assertEqual(
                    history_types,
                    [TicketActionType.RESOLUTION_REJECTED, TicketActionType.UNASSIGNED],
                )

    def test_reject_resolution_keeps_admin_assignee_when_ticket_has_no_department(self):
        temp_dept = self.create_department('Silinecek_Admin')
        admin_assignee = self.create_user('deptsiz_admin', Role.ADMIN, None)
        ticket = self.create_ticket(self.sender, temp_dept)
        ticket.take_into_process(admin_assignee)
        ticket.mark_resolved('Cozuldu')

        temp_dept.delete()
        ticket.refresh_from_db()
        self.assertIsNone(ticket.department_id)

        self.client.force_login(self.sender)
        resp = self.client.post(
            reverse('tickets:ticket_reject_resolution', args=[ticket.pk]),
            {'reason': 'Tekrar kontrol edin'},
        )
        self.assertEqual(resp.status_code, 302)
        ticket.refresh_from_db()
        self.assertEqual(ticket.status, Status.IN_PROGRESS)
        self.assertEqual(ticket.assigned_to, admin_assignee)
        self.assertEqual(ticket.reopen_count, 1)
        history_types = list(
            ticket.history.order_by('created_at', 'pk').values_list('action_type', flat=True)
        )
        self.assertEqual(history_types, [TicketActionType.RESOLUTION_REJECTED])

    def test_reject_resolution_releases_agent_of_another_department_when_ticket_has_none(self):
        temp_dept = self.create_department('Silinecek_BT')
        assignee = self.create_user('aktarilan_ajan', Role.AGENT, temp_dept)
        ticket = self.create_ticket(self.sender, temp_dept)
        ticket.take_into_process(assignee)
        ticket.mark_resolved('Cozuldu')

        temp_dept.delete()
        assignee.department = self.create_department('Yeni_BT')
        assignee.save(update_fields=['department'])
        self.client.force_login(assignee)
        self.assertEqual(
            self.client.get(reverse('tickets:ticket_detail', args=[ticket.pk])).status_code, 404,
        )

        self.client.force_login(self.sender)
        self.client.post(
            reverse('tickets:ticket_reject_resolution', args=[ticket.pk]),
            {'reason': 'Hala devam ediyor'},
        )
        ticket.refresh_from_db()
        self.assertEqual((ticket.status, ticket.assigned_to_id), (Status.OPEN, None))

    def test_work_duration_excludes_open_wait_after_unassigned_rejection(self):
        assignee = self.create_user('sure_ajani', Role.AGENT, self.dept)
        ticket = self._resolved_ticket(assignee)
        now = timezone.now()
        t_taken = now - timedelta(hours=5)
        t_resolved = now - timedelta(hours=4)
        t_rejected = now - timedelta(hours=3)
        t_retaken = now - timedelta(hours=1)
        t_resolved_again = now

        h1 = TicketHistory.objects.create(
            ticket=ticket, actor=assignee, action='Taken', action_type=TicketActionType.TAKEN,
        )
        h2 = TicketHistory.objects.create(
            ticket=ticket, actor=assignee, action='Resolved', action_type=TicketActionType.RESOLVED,
        )
        TicketHistory.objects.filter(pk=h1.pk).update(created_at=t_taken)
        TicketHistory.objects.filter(pk=h2.pk).update(created_at=t_resolved)

        assignee.role = Role.EMPLOYEE
        assignee.save(update_fields=['role'])

        self.client.force_login(self.sender)
        with patch('django.utils.timezone.now', return_value=t_rejected):
            self.client.post(
                reverse('tickets:ticket_reject_resolution', args=[ticket.pk]),
                {'reason': 'Devam ediyor'},
            )
        TicketHistory.objects.filter(
            ticket=ticket,
            action_type__in=(TicketActionType.RESOLUTION_REJECTED, TicketActionType.UNASSIGNED),
        ).update(created_at=t_rejected)

        h3 = TicketHistory.objects.create(
            ticket=ticket, actor=self.colleague, action='Taken', action_type=TicketActionType.TAKEN,
        )
        h4 = TicketHistory.objects.create(
            ticket=ticket, actor=self.colleague, action='Resolved', action_type=TicketActionType.RESOLVED,
        )
        TicketHistory.objects.filter(pk=h3.pk).update(created_at=t_retaken)
        TicketHistory.objects.filter(pk=h4.pk).update(created_at=t_resolved_again)

        ticket.refresh_from_db()
        # 1 hour before first resolution + 1 hour after second agent took it = 2 hours.
        self.assertEqual(ticket.work_duration, timedelta(hours=2))
