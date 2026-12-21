from html.parser import HTMLParser
from unittest.mock import Mock, patch

from django.contrib.messages import get_messages
from django.contrib.messages.storage.fallback import FallbackStorage
from django.contrib.sessions.middleware import SessionMiddleware
from django.db import DatabaseError, connection
from django.test import RequestFactory, TestCase
from django.test.utils import CaptureQueriesContext
from django.urls import reverse

from departments.models import Category, Department
from departments.views import department_change_member_role
from identity.models import AuditLog, Role, User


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
