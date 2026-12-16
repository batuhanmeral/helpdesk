from unittest.mock import patch

from django.db import DatabaseError
from django.test import TestCase
from django.urls import reverse

from departments.models import Category, Department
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
        self.admin2.is_active = False
        self.admin2.save(update_fields=['is_active'])
        # Simulate another admin request where admin is the sole remaining active admin.
        self.client.force_login(self.admin2)
        # Re-check with an active admin attempting to demote the only active admin in DB:
        self.admin2.is_active = True
        self.admin2.save(update_fields=['is_active'])
        self.client.force_login(self.admin2)
        # Deactivate admin2 directly in DB to simulate a concurrent deactivation race.
        User.objects.filter(pk=self.admin2.pk).update(is_active=False)

        url = reverse(
            'departments:department_change_member_role',
            kwargs={'pk': self.dept_a.pk, 'user_pk': self.admin.pk},
        )
        resp = self.client.post(url, {'role': Role.EMPLOYEE})
        self.assertEqual(resp.status_code, 302)
        self.admin.refresh_from_db()
        self.assertEqual(self.admin.role, Role.ADMIN)
