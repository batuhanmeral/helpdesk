from django.test import TestCase
from django.urls import reverse

from departments.models import Category
from identity.models import Role
from tickets.models import CannedResponse, TicketComment
from tickets.views import CannedResponseForm

from .factories import TicketFactoryMixin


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
