from datetime import timedelta
from unittest.mock import patch
from urllib.parse import urlencode

from django.core.files.uploadedfile import SimpleUploadedFile
from django.core.management import call_command
from django.db import DatabaseError, transaction
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone
from django.utils.html import escape

from departments.models import Category
from identity.models import AuditLog, Role
from notifications.models import Notification
from tickets.business_hours import add_business_hours
from tickets.models import (
    AUTO_CLOSE_DAYS,
    Priority,
    Status,
    Tag,
    Ticket,
    TicketActionType,
    TicketAttachment,
    TicketComment,
    TicketHistory,
    TicketQuerySet,
)

from .factories import TicketFactoryMixin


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

    def test_comment_rechecks_department_after_transfer_under_lock(self):
        ticket = self.create_ticket(self.sender, self.dept)
        original = Ticket.objects.select_for_update

        def transfer(*args, **kwargs):
            Ticket.objects.filter(pk=ticket.pk).update(department=self.other)
            return original(*args, **kwargs)

        with patch.object(Ticket.objects, 'select_for_update', side_effect=transfer):
            response = self.post(self.agent, 'add_comment', ticket, content='Note', is_internal='1')
        self.assertEqual(response.status_code, 403)
        self.assertFalse(TicketComment.objects.exists())
        self.assertFalse(Notification.objects.exists())

    def test_update_delete_and_attachment_delete_lock_ticket_row(self):
        ticket = self.create_ticket(self.sender, self.dept)
        attachment = ticket.attachments.create(file=self.pdf(), uploaded_by=self.sender)

        # GET on ticket_update does not lock.
        self.client.force_login(self.sender)
        with patch.object(
            Ticket.objects, 'select_for_update', wraps=Ticket.objects.select_for_update,
        ) as get_lock:
            self.assertEqual(self.client.get(reverse('tickets:ticket_update', args=[ticket.pk])).status_code, 200)
        get_lock.assert_not_called()

        for user, route, target, data in [
            (self.sender, 'update', ticket, self.form),
            (self.sender, 'attachment_delete', attachment, {}),
            (self.sender, 'delete', ticket, {}),
        ]:
            with self.subTest(route=route), patch.object(
                Ticket.objects, 'select_for_update', wraps=Ticket.objects.select_for_update,
            ) as lock:
                response = self.post(user, route, target, **data)
                self.assertEqual(response.status_code, 302)
                lock.assert_called_once_with(of=('self',))

    def test_ticket_update_rechecks_under_lock_and_saves_only_form_and_derived_fields(self):
        from django.db import connection

        # 1. Requester POST sees concurrent assignment when lock is acquired -> 404, unchanged.
        ticket = self.create_ticket(self.sender, self.dept)
        orig_sfu = Ticket.objects.select_for_update

        def assign_on_lock(*args, **kwargs):
            self.assertTrue(connection.in_atomic_block)
            Ticket.objects.filter(pk=ticket.pk).update(status=Status.IN_PROGRESS, assigned_to=self.agent)
            return orig_sfu(*args, **kwargs)

        with patch.object(Ticket.objects, 'select_for_update', side_effect=assign_on_lock):
            resp = self.post(self.sender, 'update', ticket, **{**self.form, 'subject': 'Blocked'})
        self.assertEqual(resp.status_code, 404)
        ticket.refresh_from_db()
        self.assertEqual(ticket.status, Status.IN_PROGRESS)
        self.assertEqual(ticket.assigned_to, self.agent)
        self.assertNotEqual(ticket.subject, 'Blocked')

        # 2. Admin POST sees concurrent assignment when lock is acquired -> department stays fixed.
        admin_ticket = self.create_ticket(self.sender, self.dept)

        def assign_admin_ticket_on_lock(*args, **kwargs):
            self.assertTrue(connection.in_atomic_block)
            Ticket.objects.filter(pk=admin_ticket.pk).update(status=Status.IN_PROGRESS, assigned_to=self.agent)
            return orig_sfu(*args, **kwargs)

        with patch.object(Ticket.objects, 'select_for_update', side_effect=assign_admin_ticket_on_lock):
            resp = self.post(
                self.admin, 'update', admin_ticket,
                **{**self.form, 'department': self.other.pk, 'subject': 'AdminEdit'},
            )
        self.assertEqual(resp.status_code, 302)
        admin_ticket.refresh_from_db()
        self.assertEqual(admin_ticket.department, self.dept)
        self.assertEqual(admin_ticket.assigned_to, self.agent)
        self.assertEqual(admin_ticket.subject, 'AdminEdit')

        # 3. Same priority does not overwrite sla_due_at or non-form columns, updates updated_at.
        edit_ticket = self.create_ticket(self.sender, self.dept, priority=Priority.NORMAL)
        custom_due = edit_ticket.sla_due_at + timedelta(days=10)
        old_updated = edit_ticket.updated_at - timedelta(hours=1)
        Ticket.objects.filter(pk=edit_ticket.pk).update(sla_due_at=custom_due, updated_at=old_updated)
        orig_save = Ticket.save

        def concurrent_note_save(instance, *args, **kwargs):
            Ticket.objects.filter(pk=instance.pk).update(resolution_note='Concurrent note')
            return orig_save(instance, *args, **kwargs)

        with patch.object(Ticket, 'save', autospec=True, side_effect=concurrent_note_save):
            resp = self.post(self.sender, 'update', edit_ticket, **{**self.form, 'subject': 'SamePrio'})
        self.assertEqual(resp.status_code, 302)
        edit_ticket.refresh_from_db()
        self.assertEqual(edit_ticket.subject, 'SamePrio')
        self.assertEqual(edit_ticket.sla_due_at, custom_due)
        self.assertEqual(edit_ticket.resolution_note, 'Concurrent note')
        self.assertGreater(edit_ticket.updated_at, old_updated)

        # 4. Changing priority recalculates and persists sla_due_at while still preserving non-form fields.
        with patch.object(Ticket, 'save', autospec=True, side_effect=concurrent_note_save):
            resp = self.post(
                self.sender, 'update', edit_ticket,
                **{**self.form, 'subject': 'UrgentEdit', 'priority': Priority.URGENT},
            )
        self.assertEqual(resp.status_code, 302)
        edit_ticket.refresh_from_db()
        self.assertEqual(edit_ticket.priority, Priority.URGENT)
        self.assertEqual(edit_ticket.sla_due_at, add_business_hours(edit_ticket.created_at, 4))
        self.assertEqual(edit_ticket.resolution_note, 'Concurrent note')

    def test_bulk_action_locks_tickets_in_pk_order(self):
        from django.db import connection
        from django.test.utils import CaptureQueriesContext

        for action, status in [
            ('resolve', Status.IN_PROGRESS),
            ('reopen', Status.CLOSED),
            ('priority:URGENT', Status.OPEN),
            ('delete', Status.OPEN),
        ]:
            with self.subTest(action=action):
                ids = [self.create_ticket(self.sender, self.dept, status=status).pk for _ in range(2)]
                with (
                    CaptureQueriesContext(connection) as queries,
                    patch.object(Ticket.objects, 'select_for_update', wraps=Ticket.objects.select_for_update) as lock,
                ):
                    resp = self.post(self.admin, 'bulk_action', action=action, ticket_ids=ids)
                self.assertEqual(resp.status_code, 302)
                lock.assert_called_once_with(of=('self',))
                ticket_selects = [
                    q['sql'] for q in queries
                    if q['sql'].startswith('SELECT') and '"tickets_ticket"' in q['sql'] and 'IN (' in q['sql']
                ]
                self.assertTrue(
                    any('ORDER BY "tickets_ticket"."id" ASC' in sql for sql in ticket_selects),
                    f'Expected PK ordering in bulk {action} lock query, got: {ticket_selects}',
                )

    def test_auto_close_rechecks_candidates_under_lock(self):
        old = timezone.now() - timedelta(days=AUTO_CLOSE_DAYS + 1)
        rejected, recent, eligible = [
            self.create_ticket(
                self.sender, self.dept, assigned_to=self.agent,
                status=Status.RESOLVED, resolved_at=old,
            )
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

    def test_ticket_update_saves_many_to_many_tags_with_targeted_save(self):
        tag_a = Tag.objects.create(name='Network')
        tag_b = Tag.objects.create(name='Hardware')
        tag_c = Tag.objects.create(name='UrgentTag')
        ticket = self.create_ticket(self.sender, self.dept)
        ticket.tags.set([tag_a])
        orig_save = Ticket.save

        def concurrent_note_save(instance, *args, **kwargs):
            Ticket.objects.filter(pk=instance.pk).update(resolution_note='Keep note')
            return orig_save(instance, *args, **kwargs)

        with patch.object(Ticket, 'save', autospec=True, side_effect=concurrent_note_save):
            resp = self.post(
                self.sender, 'update', ticket,
                **{**self.form, 'tags': [tag_b.pk, tag_c.pk]},
            )
        self.assertEqual(resp.status_code, 302)
        ticket.refresh_from_db()
        self.assertEqual(set(ticket.tags.all()), {tag_b, tag_c})
        self.assertEqual(ticket.resolution_note, 'Keep note')

        resp = self.post(self.sender, 'update', ticket, **self.form)
        self.assertEqual(resp.status_code, 302)
        self.assertEqual(list(ticket.tags.all()), [])

    def test_delete_and_attachment_delete_recheck_permissions_under_lock(self):
        from django.db import connection

        manager = self.create_user('lock_mgr', Role.MANAGER, self.dept)
        orig_sfu = Ticket.objects.select_for_update

        # 1. Requester delete denied when ticket moves out of OPEN before lock acquisition.
        t_sender_del = self.create_ticket(self.sender, self.dept)

        def take_before_delete_lock(*args, **kwargs):
            self.assertTrue(connection.in_atomic_block)
            Ticket.objects.filter(pk=t_sender_del.pk).update(
                status=Status.IN_PROGRESS, assigned_to=self.agent,
            )
            return orig_sfu(*args, **kwargs)

        with patch.object(Ticket.objects, 'select_for_update', side_effect=take_before_delete_lock):
            resp = self.post(self.sender, 'delete', t_sender_del)
        self.assertEqual(resp.status_code, 403)
        self.assertTrue(Ticket.objects.filter(pk=t_sender_del.pk).exists())
        self.assertFalse(AuditLog.objects.exists())

        # 2. Manager delete denied when ticket transfers to another department before lock.
        t_mgr_del = self.create_ticket(self.sender, self.dept)

        def transfer_before_delete_lock(*args, **kwargs):
            self.assertTrue(connection.in_atomic_block)
            Ticket.objects.filter(pk=t_mgr_del.pk).update(department=self.other)
            return orig_sfu(*args, **kwargs)

        with patch.object(Ticket.objects, 'select_for_update', side_effect=transfer_before_delete_lock):
            resp = self.post(manager, 'delete', t_mgr_del)
        self.assertEqual(resp.status_code, 403)
        self.assertTrue(Ticket.objects.filter(pk=t_mgr_del.pk).exists())
        self.assertFalse(AuditLog.objects.exists())

        # 3. Requester attachment_delete on non-own upload denied when ticket is assigned before lock.
        t_sender_att = self.create_ticket(self.sender, self.dept)
        att_admin = t_sender_att.attachments.create(file=self.pdf(), uploaded_by=self.admin)

        def assign_before_att_lock(*args, **kwargs):
            self.assertTrue(connection.in_atomic_block)
            Ticket.objects.filter(pk=t_sender_att.pk).update(
                status=Status.IN_PROGRESS, assigned_to=self.agent,
            )
            return orig_sfu(*args, **kwargs)

        with patch.object(Ticket.objects, 'select_for_update', side_effect=assign_before_att_lock):
            resp = self.post(self.sender, 'attachment_delete', att_admin)
        self.assertEqual(resp.status_code, 403)
        self.assertTrue(TicketAttachment.objects.filter(pk=att_admin.pk).exists())
        self.assertFalse(AuditLog.objects.exists())

        # 4. Manager attachment_delete denied when ticket transfers before lock.
        t_mgr_att = self.create_ticket(self.sender, self.dept)
        att_sender = t_mgr_att.attachments.create(file=self.pdf(), uploaded_by=self.sender)

        def transfer_before_att_lock(*args, **kwargs):
            self.assertTrue(connection.in_atomic_block)
            Ticket.objects.filter(pk=t_mgr_att.pk).update(department=self.other)
            return orig_sfu(*args, **kwargs)

        with patch.object(Ticket.objects, 'select_for_update', side_effect=transfer_before_att_lock):
            resp = self.post(manager, 'attachment_delete', att_sender)
        self.assertEqual(resp.status_code, 403)
        self.assertTrue(TicketAttachment.objects.filter(pk=att_sender.pk).exists())
        self.assertFalse(AuditLog.objects.exists())

    def test_auto_close_locks_tickets_in_pk_order(self):
        from django.db import connection
        from django.test.utils import CaptureQueriesContext

        old = timezone.now() - timedelta(days=AUTO_CLOSE_DAYS + 1)
        first = self.create_ticket(self.sender, self.dept, status=Status.RESOLVED, resolved_at=old)
        second = self.create_ticket(self.sender, self.dept, status=Status.RESOLVED, resolved_at=old)
        closed_order = []
        orig_auto_close = Ticket.auto_close

        def record_auto_close(instance):
            closed_order.append(instance.pk)
            return orig_auto_close(instance)

        with (
            patch.object(Ticket, 'auto_close', autospec=True, side_effect=record_auto_close),
            patch.object(
                TicketQuerySet, 'select_for_update', autospec=True, side_effect=TicketQuerySet.select_for_update,
            ) as lock,
            CaptureQueriesContext(connection) as queries,
        ):
            call_command('auto_close_resolved', verbosity=0)

        self.assertEqual(lock.call_count, 2)
        self.assertTrue(all(call.kwargs == {'of': ('self',)} for call in lock.call_args_list))
        self.assertEqual(closed_order, [first.pk, second.pk])
        ticket_selects = [
            q['sql'] for q in queries
            if q['sql'].startswith('SELECT') and '"tickets_ticket"' in q['sql'] and 'COUNT(' not in q['sql']
        ]
        self.assertTrue(ticket_selects)
        self.assertTrue(
            all(
                'ORDER BY "tickets_ticket"."id" ASC' in sql or 'ORDER BY 1 ASC' in sql
                for sql in ticket_selects
            ),
            f'Expected PK ordering in auto_close_resolved queries, got: {ticket_selects}',
        )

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
