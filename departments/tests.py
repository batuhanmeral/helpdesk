from html.parser import HTMLParser
from unittest.mock import Mock, patch

from django.contrib.messages import get_messages
from django.contrib.messages.storage.fallback import FallbackStorage
from django.contrib.sessions.middleware import SessionMiddleware
from django.db import DatabaseError, connection
from django.test import RequestFactory, TestCase
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import translation

from departments.models import Category, Department
from departments.views import department_change_member_role
from identity.models import AuditLog, Role, User
from tickets.models import Status, Ticket


class DepartmentAccessControlTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.dept_a = Department.objects.create(name='Bilgi Islem', description='IT')
        cls.dept_b = Department.objects.create(name='Muhasebe', description='Finance')
        cls.cat_a = Category.objects.create(department=cls.dept_a, name='Ag', description='Network')
        cls.cat_b = Category.objects.create(department=cls.dept_b, name='Fatura', description='Invoice')

        cls.admin = User.objects.create_user(
            username='admin1',
            password='StrongPassword!23',
            role=Role.ADMIN,
            department=cls.dept_a,
        )
        cls.admin2 = User.objects.create_user(
            username='admin2',
            password='StrongPassword!23',
            role=Role.ADMIN,
            department=cls.dept_a,
        )
        cls.manager_a = User.objects.create_user(
            username='manager_a',
            password='StrongPassword!23',
            role=Role.MANAGER,
            department=cls.dept_a,
        )
        cls.manager_a2 = User.objects.create_user(
            username='manager_a2',
            password='StrongPassword!23',
            role=Role.MANAGER,
            department=cls.dept_a,
        )
        cls.manager_no_dept = User.objects.create_user(
            username='manager_none',
            password='StrongPassword!23',
            role=Role.MANAGER,
            department=None,
        )
        cls.agent_a = User.objects.create_user(
            username='agent_a',
            password='StrongPassword!23',
            role=Role.AGENT,
            department=cls.dept_a,
        )
        cls.free_agent = User.objects.create_user(
            username='free_agent',
            password='StrongPassword!23',
            role=Role.AGENT,
            department=None,
        )

    # H1: DepartmentUpdateView scope checked in get_queryset before saving
    def test_manager_cannot_update_other_department(self):
        self.client.force_login(self.manager_a)
        url = reverse('departments:department_update', kwargs={'pk': self.dept_b.pk})

        get_resp = self.client.get(url)
        self.assertEqual(get_resp.status_code, 404)

        post_resp = self.client.post(url, {
            'name': 'Ele Gecirildi',
            'description': 'Degisti',
            'auto_assign_enabled': 'on',
        })
        self.assertEqual(post_resp.status_code, 404)
        self.dept_b.refresh_from_db()
        self.assertEqual(self.dept_b.name, 'Muhasebe')
        self.assertEqual(self.dept_b.description, 'Finance')

    def test_manager_without_department_cannot_update_any_department(self):
        self.client.force_login(self.manager_no_dept)
        url = reverse('departments:department_update', kwargs={'pk': self.dept_a.pk})

        self.assertEqual(self.client.get(url).status_code, 404)
        post_resp = self.client.post(url, {
            'name': 'Degisti',
            'description': 'Degisti',
        })
        self.assertEqual(post_resp.status_code, 404)
        self.dept_a.refresh_from_db()
        self.assertEqual(self.dept_a.name, 'Bilgi Islem')

    def test_manager_can_update_own_department(self):
        self.client.force_login(self.manager_a)
        url = reverse('departments:department_update', kwargs={'pk': self.dept_a.pk})

        self.assertEqual(self.client.get(url).status_code, 200)
        post_resp = self.client.post(url, {
            'name': 'Bilgi Teknolojileri',
            'description': 'Yeni aciklama',
            'auto_assign_enabled': 'on',
        })
        self.assertEqual(post_resp.status_code, 302)
        self.dept_a.refresh_from_db()
        self.assertEqual(self.dept_a.name, 'Bilgi Teknolojileri')

    def test_admin_can_update_any_department(self):
        self.client.force_login(self.admin)
        url = reverse('departments:department_update', kwargs={'pk': self.dept_b.pk})
        post_resp = self.client.post(url, {
            'name': 'Finans',
            'description': 'Guncel',
            'auto_assign_enabled': 'on',
        })
        self.assertEqual(post_resp.status_code, 302)
        self.dept_b.refresh_from_db()
        self.assertEqual(self.dept_b.name, 'Finans')

    # H3: MANAGER cannot change the role of an ADMIN in their department
    def test_manager_cannot_demote_admin_in_own_department(self):
        self.client.force_login(self.manager_a)
        url = reverse(
            'departments:department_change_member_role',
            kwargs={'pk': self.dept_a.pk, 'user_pk': self.admin.pk},
        )
        resp = self.client.post(url, {'role': Role.EMPLOYEE})
        self.assertEqual(resp.status_code, 403)
        self.admin.refresh_from_db()
        self.assertEqual(self.admin.role, Role.ADMIN)

    def test_manager_cannot_demote_other_manager_in_own_department(self):
        self.client.force_login(self.manager_a)
        url = reverse(
            'departments:department_change_member_role',
            kwargs={'pk': self.dept_a.pk, 'user_pk': self.manager_a2.pk},
        )
        resp = self.client.post(url, {'role': Role.AGENT})
        self.assertEqual(resp.status_code, 403)
        self.manager_a2.refresh_from_db()
        self.assertEqual(self.manager_a2.role, Role.MANAGER)

    def test_manager_can_change_agent_role_in_own_department(self):
        self.client.force_login(self.manager_a)
        url = reverse(
            'departments:department_change_member_role',
            kwargs={'pk': self.dept_a.pk, 'user_pk': self.agent_a.pk},
        )
        resp = self.client.post(url, {'role': Role.EMPLOYEE})
        self.assertEqual(resp.status_code, 302)
        self.agent_a.refresh_from_db()
        self.assertEqual(self.agent_a.role, Role.EMPLOYEE)
        self.assertTrue(
            AuditLog.objects.filter(action__contains='agent_a').exists()
        )

    def test_role_change_rolls_back_when_audit_log_fails(self):
        self.client.force_login(self.manager_a)
        url = reverse(
            'departments:department_change_member_role',
            kwargs={'pk': self.dept_a.pk, 'user_pk': self.agent_a.pk},
        )
        with patch('departments.views.audit_log', side_effect=DatabaseError('audit failed')):
            with self.assertRaises(DatabaseError):
                self.client.post(url, {'role': Role.EMPLOYEE})
        self.agent_a.refresh_from_db()
        self.assertEqual(self.agent_a.role, Role.AGENT)

    # H5: Category CRUD scoped to manager's own department (GET and POST)
    def test_manager_cannot_create_category_in_other_department(self):
        self.client.force_login(self.manager_a)
        url = reverse('departments:category_create', kwargs={'dept_pk': self.dept_b.pk})

        self.assertEqual(self.client.get(url).status_code, 403)
        resp = self.client.post(url, {'name': 'Yetkisiz', 'description': ''})
        self.assertEqual(resp.status_code, 403)
        self.assertFalse(Category.objects.filter(department=self.dept_b, name='Yetkisiz').exists())

    def test_manager_cannot_update_or_delete_category_in_other_department(self):
        self.client.force_login(self.manager_a)

        update_url = reverse('departments:category_update', kwargs={'pk': self.cat_b.pk})
        self.assertEqual(self.client.get(update_url).status_code, 404)
        self.assertEqual(
            self.client.post(update_url, {'name': 'Degisti', 'description': ''}).status_code,
            404,
        )
        self.cat_b.refresh_from_db()
        self.assertEqual(self.cat_b.name, 'Fatura')

        delete_url = reverse('departments:category_delete', kwargs={'pk': self.cat_b.pk})
        self.assertEqual(self.client.get(delete_url).status_code, 404)
        self.assertEqual(self.client.post(delete_url).status_code, 404)
        self.assertTrue(Category.objects.filter(pk=self.cat_b.pk).exists())

    def test_manager_without_department_cannot_manage_any_category(self):
        self.client.force_login(self.manager_no_dept)

        create_url = reverse('departments:category_create', kwargs={'dept_pk': self.dept_a.pk})
        self.assertEqual(self.client.get(create_url).status_code, 403)
        self.assertEqual(
            self.client.post(create_url, {'name': 'Yeni', 'description': ''}).status_code,
            403,
        )
        self.assertFalse(Category.objects.filter(name='Yeni').exists())

        update_url = reverse('departments:category_update', kwargs={'pk': self.cat_a.pk})
        self.assertEqual(self.client.get(update_url).status_code, 404)
        self.assertEqual(
            self.client.post(update_url, {'name': 'Degisti', 'description': ''}).status_code,
            404,
        )
        self.cat_a.refresh_from_db()
        self.assertEqual(self.cat_a.name, 'Ag')

        delete_url = reverse('departments:category_delete', kwargs={'pk': self.cat_a.pk})
        self.assertEqual(self.client.get(delete_url).status_code, 404)
        self.assertEqual(self.client.post(delete_url).status_code, 404)
        self.assertTrue(Category.objects.filter(pk=self.cat_a.pk).exists())

    def test_manager_can_crud_category_in_own_department(self):
        self.client.force_login(self.manager_a)

        create_url = reverse('departments:category_create', kwargs={'dept_pk': self.dept_a.pk})
        self.assertEqual(self.client.get(create_url).status_code, 200)
        resp = self.client.post(create_url, {'name': 'VPN', 'description': 'Erisim'})
        self.assertEqual(resp.status_code, 302)
        cat = Category.objects.get(department=self.dept_a, name='VPN')

        update_url = reverse('departments:category_update', kwargs={'pk': cat.pk})
        self.assertEqual(self.client.get(update_url).status_code, 200)
        self.assertEqual(
            self.client.post(update_url, {'name': 'VPN Destek', 'description': 'Erisim'}).status_code,
            302,
        )
        cat.refresh_from_db()
        self.assertEqual(cat.name, 'VPN Destek')

        delete_url = reverse('departments:category_delete', kwargs={'pk': cat.pk})
        self.assertEqual(self.client.get(delete_url).status_code, 200)
        self.assertEqual(self.client.post(delete_url).status_code, 302)
        self.assertFalse(Category.objects.filter(pk=cat.pk).exists())

    def test_admin_can_create_and_delete_category_in_any_department(self):
        self.client.force_login(self.admin)
        create_url = reverse('departments:category_create', kwargs={'dept_pk': self.dept_b.pk})
        self.assertEqual(self.client.get(create_url).status_code, 200)
        self.assertEqual(
            self.client.post(create_url, {'name': 'Vergi', 'description': ''}).status_code,
            302,
        )
        cat = Category.objects.get(department=self.dept_b, name='Vergi')
        delete_url = reverse('departments:category_delete', kwargs={'pk': cat.pk})
        self.assertEqual(self.client.post(delete_url).status_code, 302)
        self.assertFalse(Category.objects.filter(pk=cat.pk).exists())

    # H21: Non-numeric user_id in department_add_personnel must not give 500
    def test_add_personnel_non_numeric_user_id_does_not_500(self):
        self.client.force_login(self.admin)
        url = reverse('departments:department_add_personnel', kwargs={'pk': self.dept_a.pk})

        for bad_id in ('abc', '999999999999999999999999999', '-1', '²'):
            resp = self.client.post(url, {'user_id': bad_id})
            self.assertEqual(resp.status_code, 302)
        self.free_agent.refresh_from_db()
        self.assertIsNone(self.free_agent.department)

    # H19: Last active admin cannot be demoted through department_change_member_role
    def test_last_active_admin_cannot_be_demoted_via_department_role_change(self):
        # Keep an authenticated stale admin2 object while deactivating it in DB
        # so the view runs (rather than login_required redirecting to login).
        acting_admin = User.objects.get(pk=self.admin2.pk)
        User.objects.filter(pk=self.admin2.pk).update(is_active=False)

        url = reverse(
            'departments:department_change_member_role',
            kwargs={'pk': self.dept_a.pk, 'user_pk': self.admin.pk},
        )
        request = RequestFactory().post(url, {'role': Role.EMPLOYEE})
        request.user = acting_admin
        SessionMiddleware(lambda r: None).process_request(request)
        request.session.save()
        request._messages = FallbackStorage(request)

        resp = department_change_member_role(request, pk=self.dept_a.pk, user_pk=self.admin.pk)
        self.assertEqual(resp.status_code, 302)
        self.assertEqual(
            resp['Location'],
            reverse('departments:department_detail', kwargs={'pk': self.dept_a.pk}),
        )
        self.assertIn(
            'Sistemdeki son aktif adminin rolü değiştirilemez.',
            [m.message for m in get_messages(request)],
        )
        self.admin.refresh_from_db()
        self.assertEqual(self.admin.role, Role.ADMIN)

    def test_duplicate_category_name_in_same_department_shows_form_error(self):
        self.client.force_login(self.admin)

        create_url = reverse('departments:category_create', kwargs={'dept_pk': self.dept_a.pk})
        resp = self.client.post(create_url, {'name': 'Ag', 'description': 'Duplicate'})
        self.assertEqual(resp.status_code, 200)
        self.assertIn('name', resp.context['form'].errors)
        self.assertContains(resp, resp.context['form'].errors['name'][0])
        self.assertEqual(Category.objects.filter(department=self.dept_a, name='Ag').count(), 1)

        # Same name in a different department is allowed.
        other_create_url = reverse('departments:category_create', kwargs={'dept_pk': self.dept_b.pk})
        self.assertEqual(
            self.client.post(other_create_url, {'name': 'Ag', 'description': 'Other dept'}).status_code,
            302,
        )
        self.assertTrue(Category.objects.filter(department=self.dept_b, name='Ag').exists())

        # CategoryUpdateView rejects renaming to an existing name in the same department.
        second_cat = Category.objects.create(department=self.dept_a, name='VPN', description='Old')
        update_url = reverse('departments:category_update', kwargs={'pk': second_cat.pk})
        resp_upd = self.client.post(update_url, {'name': 'Ag', 'description': 'Changed'})
        self.assertEqual(resp_upd.status_code, 200)
        self.assertIn('name', resp_upd.context['form'].errors)
        second_cat.refresh_from_db()
        self.assertEqual(second_cat.name, 'VPN')
        self.assertEqual(second_cat.description, 'Old')

        # Updating description while keeping its own name succeeds.
        resp_same = self.client.post(update_url, {'name': 'VPN', 'description': 'Updated'})
        self.assertEqual(resp_same.status_code, 302)
        second_cat.refresh_from_db()
        self.assertEqual(second_cat.description, 'Updated')

    def test_department_change_member_role_refuses_superuser(self):
        super_admin = User.objects.create_superuser(
            username='super_dept',
            email='super@example.com',
            password='StrongPassword!23',
            role=Role.ADMIN,
            department=self.dept_a,
        )
        self.client.force_login(self.admin)
        url = reverse(
            'departments:department_change_member_role',
            kwargs={'pk': self.dept_a.pk, 'user_pk': super_admin.pk},
        )
        resp = self.client.post(url, {'role': Role.EMPLOYEE})
        self.assertEqual(resp.status_code, 302)
        self.assertEqual(
            resp['Location'],
            reverse('departments:department_detail', kwargs={'pk': self.dept_a.pk}),
        )
        msgs = list(get_messages(resp.wsgi_request))
        self.assertTrue(any('Süper' in m.message or 'süper' in m.message for m in msgs))
        self.assertFalse(any(m.level_tag == 'success' for m in msgs))
        super_admin.refresh_from_db()
        self.assertEqual(super_admin.role, Role.ADMIN)
        self.assertFalse(AuditLog.objects.filter(action__contains='super_dept').exists())

    def test_manager_demote_form_uses_data_confirm_without_inline_js_xss(self):
        xss_name = "'+alert(1)+'"
        xss_manager = User.objects.create_user(
            username='xss_mgr',
            password='StrongPassword!23',
            first_name=xss_name,
            role=Role.MANAGER,
            department=self.dept_a,
        )
        self.client.force_login(self.admin)
        resp = self.client.get(
            reverse('departments:department_detail', kwargs={'pk': self.dept_a.pk})
        )
        self.assertEqual(resp.status_code, 200)

        class FormParser(HTMLParser):
            def __init__(self):
                super().__init__()
                self.forms = []

            def handle_starttag(self, tag, attrs):
                if tag == 'form':
                    self.forms.append(dict(attrs))

        parser = FormParser()
        parser.feed(resp.content.decode())

        expected_action = reverse(
            'departments:department_change_member_role',
            kwargs={'pk': self.dept_a.pk, 'user_pk': xss_manager.pk},
        )
        matching = [f for f in parser.forms if f.get('action') == expected_action]
        self.assertEqual(len(matching), 1)
        form_attrs = matching[0]
        self.assertEqual(form_attrs.get('onsubmit'), 'return confirm(this.dataset.confirm);')
        self.assertIn('data-confirm', form_attrs)
        self.assertIn(xss_name, form_attrs['data-confirm'])
        self.assertNotIn('&#x27;', form_attrs['data-confirm'])

    def test_department_detail_hides_add_personnel_for_employee(self):
        employee = User.objects.create_user(
            username='emp_detail',
            password='StrongPassword!23',
            role=Role.EMPLOYEE,
            department=self.dept_a,
        )
        self.client.force_login(employee)
        detail_url = reverse('departments:department_detail', kwargs={'pk': self.dept_a.pk})
        add_url = reverse('departments:department_add_personnel', kwargs={'pk': self.dept_a.pk})

        with CaptureQueriesContext(connection) as queries:
            resp = self.client.get(detail_url)

        self.assertEqual(resp.status_code, 200)
        self.assertNotIn('available_personnel', resp.context)
        self.assertFalse(
            any(
                'department_id' in q['sql'] and 'IS NULL' in q['sql'].upper()
                for q in queries.captured_queries
            )
        )
        self.assertNotContains(resp, 'Üye Ekle')
        self.assertNotContains(resp, 'addPersonnelForm')
        self.assertNotContains(resp, add_url)
        self.assertNotContains(resp, 'free_agent')

    def test_department_detail_hides_add_personnel_for_other_department_manager(self):
        manager_b = User.objects.create_user(
            username='manager_b',
            password='StrongPassword!23',
            role=Role.MANAGER,
            department=self.dept_b,
        )
        self.client.force_login(manager_b)
        detail_url = reverse('departments:department_detail', kwargs={'pk': self.dept_a.pk})
        add_url = reverse('departments:department_add_personnel', kwargs={'pk': self.dept_a.pk})

        with CaptureQueriesContext(connection) as queries:
            resp = self.client.get(detail_url)

        self.assertEqual(resp.status_code, 200)
        self.assertNotIn('available_personnel', resp.context)
        self.assertFalse(
            any(
                'department_id' in q['sql'] and 'IS NULL' in q['sql'].upper()
                for q in queries.captured_queries
            )
        )
        self.assertNotContains(resp, 'Üye Ekle')
        self.assertNotContains(resp, 'addPersonnelForm')
        self.assertNotContains(resp, add_url)
        self.assertNotContains(resp, 'free_agent')

    def test_department_detail_shows_add_personnel_for_own_manager(self):
        self.client.force_login(self.manager_a)
        detail_url = reverse('departments:department_detail', kwargs={'pk': self.dept_a.pk})
        add_url = reverse('departments:department_add_personnel', kwargs={'pk': self.dept_a.pk})

        resp = self.client.get(detail_url)

        self.assertEqual(resp.status_code, 200)
        self.assertIn('available_personnel', resp.context)
        self.assertIn(self.free_agent, list(resp.context['available_personnel']))
        self.assertContains(resp, 'Üye Ekle')
        self.assertContains(resp, 'id="addPersonnelForm"')
        self.assertContains(resp, add_url)
        self.assertContains(resp, 'free_agent')

    def test_department_detail_shows_add_personnel_for_admin(self):
        self.client.force_login(self.admin)
        detail_url = reverse('departments:department_detail', kwargs={'pk': self.dept_b.pk})
        add_url = reverse('departments:department_add_personnel', kwargs={'pk': self.dept_b.pk})

        resp = self.client.get(detail_url)

        self.assertEqual(resp.status_code, 200)
        self.assertIn('available_personnel', resp.context)
        self.assertIn(self.free_agent, list(resp.context['available_personnel']))
        self.assertContains(resp, 'Üye Ekle')
        self.assertContains(resp, 'id="addPersonnelForm"')
        self.assertContains(resp, add_url)
        self.assertContains(resp, 'free_agent')


class MembershipAuthorityTests(TestCase):
    def test_revoked_manager_cannot_change_membership(self):
        from departments.views import department_add_personnel

        department = Department.objects.create(name='Support')
        manager = User.objects.create_user(username='manager', role=Role.MANAGER, department=department)
        member = User.objects.create_user(username='member', department=department)
        agent = User.objects.create_user(username='agent', role=Role.AGENT)
        User.objects.filter(pk=manager.pk).update(role=Role.EMPLOYEE)
        for view, data, kwargs in (
            (department_change_member_role, {'role': Role.AGENT}, {'user_pk': member.pk}),
            (department_add_personnel, {'user_id': agent.pk}, {}),
        ):
            with self.subTest(view=view):
                request = RequestFactory().post('/', data)
                request.user = manager
                request._messages = Mock()
                response = view(request, pk=department.pk, **kwargs)
                self.assertEqual(response.status_code, 403)
        member.refresh_from_db()
        agent.refresh_from_db()
        self.assertEqual(member.role, Role.EMPLOYEE)
        self.assertIsNone(agent.department_id)


class DepartmentDeletionTests(TestCase):
    def setUp(self):
        self.dept = Department.objects.create(name='Destek', description='Support')
        self.other_dept = Department.objects.create(name='Finans', description='Finance')
        self.admin = User.objects.create_user(
            username='del_admin',
            password='StrongPassword!23',
            role=Role.ADMIN,
        )
        self.sender = User.objects.create_user(
            username='del_sender',
            password='StrongPassword!23',
            role=Role.EMPLOYEE,
        )
        self.agent = User.objects.create_user(
            username='del_agent',
            password='StrongPassword!23',
            role=Role.AGENT,
            department=self.dept,
        )
        self.client.force_login(self.admin)

    def _main_submit_buttons(self, html):
        class MainButtonParser(HTMLParser):
            def __init__(self):
                super().__init__()
                self.in_main = False
                self.submit_buttons = []

            def handle_starttag(self, tag, attrs):
                attr_dict = dict(attrs)
                if tag == 'main':
                    self.in_main = True
                elif self.in_main and tag == 'button' and attr_dict.get('type') == 'submit':
                    self.submit_buttons.append(attr_dict)

            def handle_endtag(self, tag):
                if tag == 'main':
                    self.in_main = False

        parser = MainButtonParser()
        parser.feed(html)
        return parser.submit_buttons

    def test_deletion_refused_with_in_progress_ticket(self):
        ticket = Ticket.objects.create(
            subject='Aktif bilet',
            message='Detay',
            sender=self.sender,
            department=self.dept,
            assigned_to=self.agent,
            status=Status.IN_PROGRESS,
        )
        Ticket.objects.create(
            subject='Acik bilet',
            message='Detay',
            sender=self.sender,
            department=self.dept,
            status=Status.OPEN,
        )
        delete_url = reverse('departments:department_delete', kwargs={'pk': self.dept.pk})
        expected_msg = (
            'Bu departmanda işlemde olan 1 bilet var. '
            'Departmanı silmek için önce bu biletleri başka bir departmana aktarın.'
        )
        expected_link = (
            f"{reverse('tickets:ticket_list')}?department={self.dept.pk}&status={Status.IN_PROGRESS}"
        )

        get_resp = self.client.get(delete_url)
        self.assertEqual(get_resp.status_code, 200)
        self.assertEqual(get_resp.context['in_progress_count'], 1)
        self.assertContains(get_resp, expected_msg)
        self.assertContains(get_resp, f'href="{expected_link}"')
        self.assertNotContains(get_resp, 'Evet, Sil')
        self.assertEqual(self._main_submit_buttons(get_resp.content.decode()), [])

        list_resp = self.client.get(expected_link)
        self.assertEqual(list_resp.status_code, 200)
        self.assertEqual(list(list_resp.context['tickets']), [ticket])

        audit_before = AuditLog.objects.count()
        post_resp = self.client.post(delete_url)
        msgs = [m.message for m in get_messages(post_resp.wsgi_request)]
        self.assertIn(expected_msg, msgs)
        self.assertRedirects(post_resp, delete_url)

        self.assertTrue(Department.objects.filter(pk=self.dept.pk, name='Destek').exists())
        ticket.refresh_from_db()
        self.assertEqual(ticket.department, self.dept)
        self.assertEqual(ticket.status, Status.IN_PROGRESS)
        self.assertEqual(ticket.assigned_to, self.agent)
        self.agent.refresh_from_db()
        self.assertEqual(self.agent.department, self.dept)
        self.assertEqual(AuditLog.objects.count(), audit_before)

    def test_deletion_succeeds_with_open_resolved_and_closed_tickets(self):
        open_ticket = Ticket.objects.create(
            subject='Acik',
            message='Detay',
            sender=self.sender,
            department=self.dept,
            status=Status.OPEN,
        )
        resolved_ticket = Ticket.objects.create(
            subject='Cozuldu',
            message='Detay',
            sender=self.sender,
            department=self.dept,
            assigned_to=self.agent,
            status=Status.RESOLVED,
        )
        closed_ticket = Ticket.objects.create(
            subject='Kapandi',
            message='Detay',
            sender=self.sender,
            department=self.dept,
            assigned_to=self.agent,
            status=Status.CLOSED,
        )
        dept_pk = self.dept.pk
        delete_url = reverse('departments:department_delete', kwargs={'pk': dept_pk})

        get_resp = self.client.get(delete_url)
        self.assertEqual(get_resp.status_code, 200)
        self.assertEqual(get_resp.context['in_progress_count'], 0)
        self.assertContains(get_resp, 'Evet, Sil')
        self.assertEqual(len(self._main_submit_buttons(get_resp.content.decode())), 1)

        post_resp = self.client.post(delete_url)
        self.assertRedirects(post_resp, reverse('departments:department_list'))
        self.assertFalse(Department.objects.filter(pk=dept_pk).exists())

        for item, expected_status in (
            (open_ticket, Status.OPEN),
            (resolved_ticket, Status.RESOLVED),
            (closed_ticket, Status.CLOSED),
        ):
            item.refresh_from_db()
            self.assertIsNone(item.department_id)
            self.assertEqual(item.status, expected_status)

        self.agent.refresh_from_db()
        self.assertIsNone(self.agent.department_id)
        self.assertTrue(
            AuditLog.objects.filter(
                category=AuditLog.Category.DEPARTMENT,
                action__contains='Destek',
            ).exists()
        )

    def test_deletion_succeeds_after_ticket_was_transferred_to_another_department(self):
        ticket = Ticket.objects.create(
            subject='Aktarilacak bilet',
            message='Detay',
            sender=self.sender,
            department=self.dept,
            assigned_to=self.agent,
            status=Status.IN_PROGRESS,
        )
        dept_pk = self.dept.pk
        transfer_resp = self.client.post(
            reverse('tickets:ticket_transfer', args=[ticket.pk]),
            {'department': self.other_dept.pk},
        )
        self.assertEqual(transfer_resp.status_code, 302)

        delete_url = reverse('departments:department_delete', kwargs={'pk': dept_pk})
        post_resp = self.client.post(delete_url)
        self.assertRedirects(post_resp, reverse('departments:department_list'))
        self.assertFalse(Department.objects.filter(pk=dept_pk).exists())
        ticket.refresh_from_db()
        self.assertEqual(ticket.department, self.other_dept)

    def test_other_department_in_progress_ticket_does_not_block_deletion(self):
        other_agent = User.objects.create_user(
            username='other_agent',
            password='StrongPassword!23',
            role=Role.AGENT,
            department=self.other_dept,
        )
        other_ticket = Ticket.objects.create(
            subject='Diger departman aktif bileti',
            message='Detay',
            sender=self.sender,
            department=self.other_dept,
            assigned_to=other_agent,
            status=Status.IN_PROGRESS,
        )
        dept_pk = self.dept.pk
        delete_url = reverse('departments:department_delete', kwargs={'pk': dept_pk})

        get_resp = self.client.get(delete_url)
        self.assertEqual(get_resp.status_code, 200)
        self.assertEqual(get_resp.context['in_progress_count'], 0)
        self.assertContains(get_resp, 'Evet, Sil')

        post_resp = self.client.post(delete_url)
        self.assertRedirects(post_resp, reverse('departments:department_list'))
        self.assertFalse(Department.objects.filter(pk=dept_pk).exists())
        self.assertTrue(Department.objects.filter(pk=self.other_dept.pk).exists())
        other_ticket.refresh_from_db()
        self.assertEqual(other_ticket.department, self.other_dept)
        self.assertEqual(other_ticket.status, Status.IN_PROGRESS)
        self.assertEqual(other_ticket.assigned_to, other_agent)

    def test_department_delete_strings_have_compiled_english_translations(self):
        with translation.override('en'):
            self.assertEqual(
                translation.gettext(
                    'Bu departmanda işlemde olan %(count)s bilet var. '
                    'Departmanı silmek için önce bu biletleri başka bir departmana aktarın.'
                ) % {'count': 2},
                'This department has 2 ticket(s) in progress. '
                'Transfer these tickets to another department before deleting the department.',
            )
            self.assertEqual(
                translation.gettext('İşlemdeki biletleri görüntüle'),
                'View tickets in progress',
            )

    def test_department_delete_page_shows_turkish_by_default_and_english_when_active(self):
        Category.objects.create(department=self.dept, name='Yazilim')
        Category.objects.create(department=self.dept, name='Donanim')
        delete_url = reverse('departments:department_delete', kwargs={'pk': self.dept.pk})

        tr_resp = self.client.get(delete_url)
        self.assertEqual(tr_resp.status_code, 200)
        self.assertContains(
            tr_resp,
            '<strong>"Destek"</strong> departmanını silmek istediğinize emin misiniz?',
        )
        self.assertContains(tr_resp, '2 kategori')
        self.assertContains(tr_resp, '1 kişi')
        self.assertNotContains(tr_resp, 'Are you sure you want to delete department')
        self.assertNotContains(tr_resp, '2 categories')
        self.assertNotContains(tr_resp, '2 items')
        self.assertNotContains(tr_resp, '1 people')

        with translation.override('en'):
            en_resp = self.client.get(delete_url, HTTP_ACCEPT_LANGUAGE='en')
        self.assertEqual(en_resp.status_code, 200)
        self.assertContains(
            en_resp,
            'Are you sure you want to delete department <strong>"Destek"</strong>?',
        )
        self.assertContains(en_resp, '2 categories')
        self.assertContains(en_resp, '1 people')
        self.assertNotContains(en_resp, 'departmanını silmek istediğinize emin misiniz?')
        self.assertNotContains(en_resp, '2 kategori')
        self.assertNotContains(en_resp, '1 kişi')
