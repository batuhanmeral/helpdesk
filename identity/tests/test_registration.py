from unittest.mock import patch

from django.contrib.messages import get_messages
from django.core.cache import cache
from django.db import DatabaseError, transaction
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from departments.models import Department
from identity.models import AuditLog, Role, User
from identity.registration import register_pending_user
from identity.views import RegisterForm, UserCreateForm
from notifications.models import Notification


class RegistrationPasswordAndApprovalTests(TestCase):
    def setUp(self):
        cache.clear()
        self.addCleanup(cache.clear)

    @classmethod
    def setUpTestData(cls):
        cls.dept = Department.objects.create(name='Bilgi Islem')
        cls.admin = User.objects.create_user(
            username='admin_main',
            password='StrongPassword!23',
            role=Role.ADMIN,
            is_active=True,
        )

    # H9: Password validators in RegisterForm and UserCreateForm
    def test_register_form_runs_password_validators_with_user_instance(self):
        for bad_pw in ('12345678', 'password', 'short1!', 'melihkaya123'):
            form = RegisterForm(data={
                'username': 'melihkaya',
                'first_name': 'Melih',
                'last_name': 'Kaya',
                'email': 'melih@example.com',
                'phone': '05551234567',
                'role': Role.EMPLOYEE,
                'password': bad_pw,
                'password_confirm': bad_pw,
            })
            self.assertFalse(form.is_valid(), f'Weak password should fail: {bad_pw}')
            self.assertIn('password', form.errors)

        valid_form = RegisterForm(data={
            'username': 'melihkaya',
            'first_name': 'Melih',
            'last_name': 'Kaya',
            'email': 'melih@example.com',
            'phone': '0555 123 45 67',
            'role': Role.EMPLOYEE,
            'password': 'Zx9!UniquePass#42',
            'password_confirm': 'Zx9!UniquePass#42',
        })
        self.assertTrue(valid_form.is_valid(), valid_form.errors)

    def test_user_create_form_runs_password_validators_with_user_instance(self):
        for bad_pw in ('1', '12345678', 'password', 'selinuser99'):
            form = UserCreateForm(data={
                'username': 'selinuser',
                'first_name': 'Selin',
                'last_name': 'Demir',
                'email': 'selin@example.com',
                'role': Role.AGENT,
                'password': bad_pw,
            })
            self.assertFalse(form.is_valid(), f'Weak password should fail: {bad_pw}')
            self.assertIn('password', form.errors)

        self.client.force_login(self.admin)
        resp = self.client.post(reverse('identity:user_create'), {
            'username': 'weakuser',
            'first_name': 'Weak',
            'last_name': 'User',
            'email': 'weak@example.com',
            'role': Role.AGENT,
            'password': '1',
        })
        self.assertEqual(resp.status_code, 200)
        self.assertFalse(User.objects.filter(username='weakuser').exists())

    # H10: Registered account is always EMPLOYEE; requested role stays in audit and admin notification
    def test_register_always_stores_employee_and_records_requested_role(self):
        resp = self.client.post(reverse('identity:register'), {
            'username': 'wantmanager',
            'first_name': 'Can',
            'last_name': 'Ozturk',
            'email': 'can@example.com',
            'phone': '05551234567',
            'role': Role.MANAGER,
            'department': self.dept.pk,
            'password': 'Zx9!UniquePass#42',
            'password_confirm': 'Zx9!UniquePass#42',
        })
        self.assertEqual(resp.status_code, 302)
        new_user = User.objects.get(username='wantmanager')
        self.assertEqual(new_user.role, Role.EMPLOYEE)
        self.assertFalse(new_user.is_active)

        audit = AuditLog.objects.filter(action__contains='wantmanager').first()
        self.assertIsNotNone(audit)
        self.assertIn('istenen rol: Yönetici', audit.action)

        notif = Notification.objects.filter(recipient=self.admin).first()
        self.assertIsNotNone(notif)
        self.assertIn('istenen rol: Yönetici', notif.message)

    def test_bulk_approve_only_activates_never_logged_in_and_reports_skipped(self):
        pending_user = User.objects.create_user(
            username='never_logged_in',
            password='StrongPassword!23',
            role=Role.EMPLOYEE,
            is_active=False,
        )
        old_deactivated = User.objects.create_user(
            username='old_deactivated',
            password='StrongPassword!23',
            role=Role.EMPLOYEE,
            is_active=False,
            last_login=timezone.now(),
        )
        self.client.force_login(self.admin)
        resp = self.client.post(reverse('identity:user_bulk_action'), {
            'action': 'approve',
            'user_ids': [str(pending_user.pk), str(old_deactivated.pk)],
        })
        self.assertEqual(resp.status_code, 302)

        pending_user.refresh_from_db()
        old_deactivated.refresh_from_db()
        self.assertTrue(pending_user.is_active)
        self.assertFalse(old_deactivated.is_active)

        msgs = [m.message for m in get_messages(resp.wsgi_request)]
        self.assertTrue(any('1 kullanıcı onaylandı' in m for m in msgs))
        self.assertTrue(any('1 deaktif hesap atlandı' in m for m in msgs))

        # Single-account reactivation from detail page still works.
        reactivate_resp = self.client.post(
            reverse('identity:user_deactivate', kwargs={'pk': old_deactivated.pk}),
        )
        self.assertEqual(reactivate_resp.status_code, 302)
        old_deactivated.refresh_from_db()
        self.assertTrue(old_deactivated.is_active)

    def test_dashboard_pending_count_skips_deactivated_accounts(self):
        admin = User.objects.create_user(username='pending_admin', password='StrongPassword!23', role=Role.ADMIN)
        User.objects.create_user(username='never_logged_in', password='StrongPassword!23', is_active=False)
        User.objects.create_user(
            username='former_user', password='StrongPassword!23', is_active=False, last_login=timezone.now(),
        )
        self.client.force_login(admin)
        self.assertEqual(self.client.get(reverse('home')).context['pending_users_count'], 1)


class RegistrationRateLimitTests(TestCase):
    def setUp(self):
        cache.clear()
        self.addCleanup(cache.clear)

    def _payload(self, idx):
        return {
            'username': f'reg_rate_{idx}',
            'first_name': 'Test',
            'last_name': 'User',
            'email': f'reg_{idx}@example.com',
            'phone': '05551234567',
            'role': Role.EMPLOYEE,
            'password': 'Zx9!UniquePass#42',
            'password_confirm': 'Zx9!UniquePass#42',
        }

    def test_register_limits_to_ten_per_hour_per_ip_using_atomic_add_and_incr(self):
        url = reverse('identity:register')

        # Invalid submissions do not consume the successful registration quota.
        for i in range(3):
            bad = self._payload(f'bad_{i}')
            bad['password_confirm'] = 'Mismatch!999'
            bad_resp = self.client.post(url, bad, REMOTE_ADDR='198.51.100.77')
            self.assertEqual(bad_resp.status_code, 200)

        with patch.object(cache, 'add', wraps=cache.add) as spy_add, \
                patch.object(cache, 'incr', wraps=cache.incr) as spy_incr, \
                patch.object(cache, 'get', wraps=cache.get) as spy_get, \
                patch.object(cache, 'set', wraps=cache.set) as spy_set:
            for i in range(10):
                resp = self.client.post(url, self._payload(i), REMOTE_ADDR='198.51.100.77')
                self.assertEqual(resp.status_code, 302)

            over_resp = self.client.post(url, self._payload(10), REMOTE_ADDR='198.51.100.77')

        self.assertEqual(over_resp.status_code, 429)
        self.assertFalse(User.objects.filter(username='reg_rate_10').exists())
        form_errors = list(over_resp.context['form'].non_field_errors())
        self.assertTrue(form_errors)
        self.assertContains(over_resp, form_errors[0], status_code=429)
        self.assertGreaterEqual(spy_add.call_count, 11)
        self.assertEqual(spy_incr.call_count, 10)
        self.assertEqual(spy_get.call_count, 0)
        self.assertEqual(spy_set.call_count, 0)

        # Another client IP behind a trusted proxy is not throttled.
        with override_settings(TRUSTED_PROXIES={'10.0.0.1'}):
            other_resp = self.client.post(
                url,
                self._payload('other_ip'),
                REMOTE_ADDR='10.0.0.1',
                HTTP_X_FORWARDED_FOR='198.51.100.88',
            )
        self.assertEqual(other_resp.status_code, 302)
        self.assertTrue(User.objects.filter(username='reg_rate_other_ip').exists())

    @patch('identity.registration.REGISTER_RATE_LIMIT', 1)
    def test_registration_quota_survives_cache_loss_and_expires_after_an_hour(self):
        User.objects.create_user(username='recipient', role=Role.ADMIN)
        url = reverse('identity:register')
        self.assertEqual(self.client.post(url, self._payload(1)).status_code, 302)
        cache.clear()
        response = self.client.post(url, self._payload(2), HTTP_X_FORWARDED_FOR='192.0.2.20',
                                    HTTP_ACCEPT_LANGUAGE='en')
        self.assertContains(response, 'Too many registrations', status_code=429)
        self.assertEqual(User.objects.count(), 2)
        self.assertEqual(AuditLog.objects.count(), 1)
        self.assertEqual(Notification.objects.count(), 1)
        AuditLog.objects.update(created_at=timezone.now() - timezone.timedelta(hours=1))
        self.assertEqual(self.client.post(url, self._payload(2)).status_code, 302)

    @patch('identity.registration.REGISTER_RATE_LIMIT', 1)
    def test_rolled_back_registration_does_not_use_quota(self):
        url = reverse('identity:register')
        with transaction.atomic():
            self.assertEqual(self.client.post(url, self._payload(1)).status_code, 302)
            transaction.set_rollback(True)
        self.assertEqual(self.client.post(url, self._payload(2)).status_code, 302)

    def test_notification_failure_rolls_back_user_and_audit_without_the_view(self):
        from django.test import RequestFactory

        User.objects.create_user(username='recipient', role=Role.ADMIN)
        request = RequestFactory().post(reverse('identity:register'), self._payload(1))
        form = RegisterForm(request.POST)
        self.assertTrue(form.is_valid(), form.errors)
        with patch.object(Notification.objects, 'bulk_create', side_effect=DatabaseError):
            with self.assertRaises(DatabaseError):
                register_pending_user(request, form)
        self.assertFalse(User.objects.filter(username='reg_rate_1').exists())
        self.assertFalse(AuditLog.objects.exists())
        self.assertFalse(Notification.objects.exists())

    def test_registration_handles_repeated_cache_eviction(self):
        with patch.object(cache, 'add', return_value=False), patch.object(cache, 'incr', side_effect=ValueError):
            response = self.client.post(reverse('identity:register'), self._payload(1))
        self.assertEqual(response.status_code, 302)

    def test_register_requests_without_known_ip_share_single_bucket(self):
        url = reverse('identity:register')
        with override_settings(TRUSTED_PROXIES={'10.0.0.1'}):
            for i in range(10):
                resp = self.client.post(
                    url,
                    self._payload(f'noip_{i}'),
                    REMOTE_ADDR='10.0.0.1',
                    HTTP_X_FORWARDED_FOR=f'invalid-ip-{i}',
                )
                self.assertEqual(resp.status_code, 302)

            over_resp = self.client.post(
                url,
                self._payload('noip_10'),
                REMOTE_ADDR='10.0.0.1',
                HTTP_X_FORWARDED_FOR='another-invalid-ip',
            )
        self.assertEqual(over_resp.status_code, 429)
        self.assertFalse(User.objects.filter(username='reg_rate_noip_10').exists())
