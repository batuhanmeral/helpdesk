import io
import tempfile
from unittest.mock import patch

from PIL import Image
from django.conf import settings
from django.contrib.messages import get_messages
from django.contrib.messages.storage.fallback import FallbackStorage
from django.contrib.sessions.middleware import SessionMiddleware
from django.core.files.uploadedfile import SimpleUploadedFile
from django.core.management import call_command
from django.core.management.base import CommandError
from django.db import DatabaseError
from django.test import RequestFactory, TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from departments.models import Department
from identity.audit import _client_ip
from identity.models import AuditLog, Role, User
from identity.views import RegisterForm, UserCreateForm, profile_update_view
from notifications.models import Notification


def _make_image_bytes(fmt='PNG', size=(16, 16)):
    buf = io.BytesIO()
    img = Image.new('RGB', size, color=(37, 99, 235))
    img.save(buf, format=fmt)
    return buf.getvalue()


class ProfileUpdateTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(
            username='emp1',
            password='StrongPassword!23',
            first_name='Ali',
            last_name='Yilmaz',
            email='ali@example.com',
            phone='05551112233',
            role=Role.EMPLOYEE,
        )
        self.url = reverse('identity:profile_update')

    def test_profile_update_rejects_html_avatar_and_keeps_db_unchanged(self):
        self.client.force_login(self.user)
        with tempfile.TemporaryDirectory() as media_root, override_settings(MEDIA_ROOT=media_root):
            bad_file = SimpleUploadedFile(
                'evil.html', b'<script>alert(1)</script>', content_type='text/html',
            )
            resp = self.client.post(self.url, {
                'first_name': 'Yeni',
                'last_name': 'Ad',
                'email': 'ali@example.com',
                'phone': '05551112233',
                'avatar': bad_file,
            })
            self.assertEqual(resp.status_code, 302)
            msgs = [m.message for m in get_messages(resp.wsgi_request)]
            self.assertTrue(msgs)

        self.user.refresh_from_db()
        self.assertEqual(self.user.first_name, 'Ali')
        self.assertFalse(bool(self.user.avatar))

    def test_profile_update_rejects_disallowed_gif_and_mismatched_extension(self):
        self.client.force_login(self.user)
        with tempfile.TemporaryDirectory() as media_root, override_settings(MEDIA_ROOT=media_root):
            gif_file = SimpleUploadedFile('anim.gif', _make_image_bytes('GIF'), content_type='image/gif')
            resp = self.client.post(self.url, {
                'first_name': 'Yeni',
                'last_name': 'Yilmaz',
                'email': 'ali@example.com',
                'phone': '05551112233',
                'avatar': gif_file,
            })
            self.assertEqual(resp.status_code, 302)
            self.user.refresh_from_db()
            self.assertEqual(self.user.first_name, 'Ali')
            self.assertFalse(bool(self.user.avatar))

            png_as_jpg = SimpleUploadedFile('fake.jpg', _make_image_bytes('PNG'), content_type='image/jpeg')
            resp = self.client.post(self.url, {
                'first_name': 'Yeni',
                'last_name': 'Yilmaz',
                'email': 'ali@example.com',
                'phone': '05551112233',
                'avatar': png_as_jpg,
            })
            self.assertEqual(resp.status_code, 302)
            self.user.refresh_from_db()
            self.assertEqual(self.user.first_name, 'Ali')
            self.assertFalse(bool(self.user.avatar))

    def test_profile_update_rejects_oversized_avatar(self):
        self.client.force_login(self.user)
        with tempfile.TemporaryDirectory() as media_root, override_settings(MEDIA_ROOT=media_root):
            # Pad a valid PNG past the 2 MB avatar limit so content check passes and size validator fires.
            big_png = _make_image_bytes('PNG') + (b'\x00' * (2 * 1024 * 1024 + 1024))
            big_file = SimpleUploadedFile('big.png', big_png, content_type='image/png')
            resp = self.client.post(self.url, {
                'first_name': 'Yeni',
                'last_name': 'Yilmaz',
                'email': 'ali@example.com',
                'phone': '05551112233',
                'avatar': big_file,
            })
            self.assertEqual(resp.status_code, 302)
            self.user.refresh_from_db()
            self.assertEqual(self.user.first_name, 'Ali')
            self.assertFalse(bool(self.user.avatar))

    def test_profile_update_accepts_valid_png_avatar(self):
        self.client.force_login(self.user)
        with tempfile.TemporaryDirectory() as media_root, override_settings(MEDIA_ROOT=media_root):
            good_file = SimpleUploadedFile('ok.png', _make_image_bytes('PNG'), content_type='image/png')
            resp = self.client.post(self.url, {
                'first_name': 'Mehmet',
                'last_name': 'Kaya',
                'email': 'mehmet@example.com',
                'phone': '0555 222 33 44',
                'avatar': good_file,
            })
            self.assertEqual(resp.status_code, 302)
            self.user.refresh_from_db()
            self.assertEqual(self.user.first_name, 'Mehmet')
            self.assertEqual(self.user.phone, '05552223344')
            self.assertTrue(bool(self.user.avatar))

    def test_profile_update_rejects_invalid_email_long_name_and_bad_phone(self):
        self.client.force_login(self.user)

        for payload in (
            {'first_name': 'Ali', 'last_name': 'Yilmaz', 'email': 'not-an-email', 'phone': ''},
            {'first_name': 'A' * 300, 'last_name': 'Yilmaz', 'email': 'ali@example.com', 'phone': ''},
            {'first_name': 'Ali', 'last_name': 'Yilmaz', 'email': 'ali@example.com', 'phone': '15551112233'},
            {'first_name': 'Ali', 'last_name': 'Yilmaz', 'email': 'ali@example.com', 'phone': '0555111'},
        ):
            resp = self.client.post(self.url, payload)
            self.assertEqual(resp.status_code, 302)
            msgs = [m.message for m in get_messages(resp.wsgi_request)]
            self.assertTrue(msgs)
            self.user.refresh_from_db()
            self.assertEqual(self.user.first_name, 'Ali')
            self.assertEqual(self.user.email, 'ali@example.com')
            self.assertEqual(self.user.phone, '05551112233')

    def test_invalid_profile_update_does_not_mutate_request_user_in_memory(self):
        factory = RequestFactory()
        request = factory.post(self.url, {
            'first_name': 'MutatedName',
            'last_name': 'MutatedLast',
            'email': 'invalid-email',
            'phone': '05551112233',
        })
        request.user = self.user
        SessionMiddleware(lambda r: None).process_request(request)
        request.session.save()
        request._messages = FallbackStorage(request)

        resp = profile_update_view(request)
        self.assertEqual(resp.status_code, 302)
        self.assertEqual(request.user.first_name, 'Ali')
        self.assertEqual(request.user.last_name, 'Yilmaz')
        self.assertEqual(request.user.email, 'ali@example.com')


class LoginLogoutAndSecurityTests(TestCase):
    def setUp(self):
        self.active_user = User.objects.create_user(
            username='active_user',
            password='StrongPassword!23',
            role=Role.EMPLOYEE,
            is_active=True,
        )
        self.inactive_user = User.objects.create_user(
            username='pending_user',
            password='StrongPassword!23',
            role=Role.EMPLOYEE,
            is_active=False,
        )
        self.login_url = reverse('identity:login')
        self.logout_url = reverse('identity:logout')

    # H6: Safe same-host next redirect
    def test_login_allows_same_host_next_and_blocks_external_next(self):
        resp = self.client.post(
            f'{self.login_url}?next=/tickets/',
            {'username': 'active_user', 'password': 'StrongPassword!23'},
        )
        self.assertEqual(resp.status_code, 302)
        self.assertEqual(resp['Location'], '/tickets/')

        for bad_next in (
            'https://evil.example/x',
            '//evil.example/x',
            'javascript:alert(1)',
        ):
            self.client.logout()
            resp = self.client.post(
                f'{self.login_url}?next={bad_next}',
                {'username': 'active_user', 'password': 'StrongPassword!23'},
            )
            self.assertEqual(resp.status_code, 302)
            self.assertEqual(resp['Location'], reverse('home'))

    # H11: Logout accepts only POST and base.html renders a POST form with CSRF
    def test_logout_requires_post(self):
        self.client.force_login(self.active_user)
        get_resp = self.client.get(self.logout_url)
        self.assertEqual(get_resp.status_code, 405)
        self.assertIn('_auth_user_id', self.client.session)

        post_resp = self.client.post(self.logout_url)
        self.assertEqual(post_resp.status_code, 302)
        self.assertEqual(post_resp['Location'], self.login_url)
        self.assertNotIn('_auth_user_id', self.client.session)

    def test_base_template_uses_post_form_for_logout(self):
        self.client.force_login(self.active_user)
        resp = self.client.get(reverse('identity:profile'))
        self.assertEqual(resp.status_code, 200)
        html = resp.content.decode()
        self.assertIn(f'<form method="post" action="{self.logout_url}">', html)
        self.assertNotIn(f'href="{self.logout_url}"', html)

    # H16: Pending approval message only with correct password, constant hashing, no unknown username in audit log
    def test_inactive_user_waiting_message_requires_correct_password(self):
        resp_wrong = self.client.post(
            self.login_url,
            {'username': 'pending_user', 'password': 'WrongPassword!99'},
        )
        msgs_wrong = [m.message for m in get_messages(resp_wrong.wsgi_request)]
        self.assertIn('Geçersiz kullanıcı adı veya şifre.', msgs_wrong)
        self.assertFalse(any('onaylanmamıştır' in m for m in msgs_wrong))

        resp_right = self.client.post(
            self.login_url,
            {'username': 'pending_user', 'password': 'StrongPassword!23'},
        )
        msgs_right = [m.message for m in get_messages(resp_right.wsgi_request)]
        self.assertTrue(any('onaylanmamıştır' in m for m in msgs_right))

    def test_unknown_username_runs_hasher_and_is_not_logged_in_audit(self):
        secret_typed_as_user = 'MySecretPasswordTypedByMistake'
        with patch.object(
            User, 'set_password', autospec=True, side_effect=User.set_password,
        ) as spy_set_pw:
            resp = self.client.post(
                self.login_url,
                {'username': secret_typed_as_user, 'password': 'SomePassword!23'},
            )
        self.assertEqual(resp.status_code, 200)
        # ModelBackend runs set_password once, and LoginView runs it once to match check_password timing.
        self.assertGreaterEqual(spy_set_pw.call_count, 2)

        msgs = [m.message for m in get_messages(resp.wsgi_request)]
        self.assertIn('Geçersiz kullanıcı adı veya şifre.', msgs)

        log = AuditLog.objects.filter(category=AuditLog.Category.AUTH).first()
        self.assertIsNotNone(log)
        self.assertIn('bilinmeyen kullanıcı', log.action)
        self.assertNotIn(secret_typed_as_user, log.action)
        self.assertNotIn(secret_typed_as_user, log.target_repr)


class RegistrationPasswordAndApprovalTests(TestCase):
    def setUp(self):
        self.dept = Department.objects.create(name='Bilgi Islem')
        self.admin = User.objects.create_user(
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


class ClientIpAtomicityLastAdminAndSeedTests(TestCase):
    def setUp(self):
        self.admin = User.objects.create_user(
            username='sole_admin',
            password='StrongPassword!23',
            role=Role.ADMIN,
            is_active=True,
        )
        self.employee = User.objects.create_user(
            username='emp_target',
            password='StrongPassword!23',
            role=Role.EMPLOYEE,
            is_active=True,
        )

    # H17: _client_ip trusts XFF only when REMOTE_ADDR is in TRUSTED_PROXIES
    def test_trusted_proxies_defaults_empty(self):
        self.assertEqual(len(settings.TRUSTED_PROXIES), 0)

    def test_client_ip_uses_remote_addr_by_default_and_ignores_spoofed_xff(self):
        factory = RequestFactory()
        req = factory.get('/', REMOTE_ADDR='192.0.2.10', HTTP_X_FORWARDED_FOR='1.2.3.4')
        with override_settings(TRUSTED_PROXIES=set()):
            self.assertEqual(_client_ip(req), '192.0.2.10')

        req_bad_xff = factory.get('/', REMOTE_ADDR='192.0.2.10', HTTP_X_FORWARDED_FOR='junk')
        with override_settings(TRUSTED_PROXIES=set()):
            self.assertEqual(_client_ip(req_bad_xff), '192.0.2.10')

    def test_client_ip_uses_last_xff_for_trusted_proxy_and_handles_invalid_values(self):
        factory = RequestFactory()
        with override_settings(TRUSTED_PROXIES={'10.0.0.1'}):
            req = factory.get(
                '/',
                REMOTE_ADDR='10.0.0.1',
                HTTP_X_FORWARDED_FOR='9.9.9.9, 203.0.113.5',
            )
            self.assertEqual(_client_ip(req), '203.0.113.5')

            req_untrusted = factory.get(
                '/',
                REMOTE_ADDR='10.0.0.2',
                HTTP_X_FORWARDED_FOR='203.0.113.5',
            )
            self.assertEqual(_client_ip(req_untrusted), '10.0.0.2')

            req_junk_xff = factory.get(
                '/',
                REMOTE_ADDR='10.0.0.1',
                HTTP_X_FORWARDED_FOR='203.0.113.5, junk',
            )
            self.assertIsNone(_client_ip(req_junk_xff))

            req_junk_remote = factory.get('/', REMOTE_ADDR='junk')
            self.assertIsNone(_client_ip(req_junk_remote))

            self.assertIsNone(_client_ip(None))

    def test_admin_actions_roll_back_if_audit_log_fails(self):
        self.client.force_login(self.admin)

        with patch('identity.views.audit_log', side_effect=DatabaseError('audit fail')):
            with self.assertRaises(DatabaseError):
                self.client.post(reverse('identity:user_delete', kwargs={'pk': self.employee.pk}))
        self.assertTrue(User.objects.filter(pk=self.employee.pk).exists())

        with patch('identity.views.audit_log', side_effect=DatabaseError('audit fail')):
            with self.assertRaises(DatabaseError):
                self.client.post(reverse('identity:user_deactivate', kwargs={'pk': self.employee.pk}))
        self.employee.refresh_from_db()
        self.assertTrue(self.employee.is_active)

        self.employee.is_active = False
        self.employee.save(update_fields=['is_active'])
        with patch('identity.views.audit_log', side_effect=DatabaseError('audit fail')):
            with self.assertRaises(DatabaseError):
                self.client.post(reverse('identity:user_approve', kwargs={'pk': self.employee.pk}))
        self.employee.refresh_from_db()
        self.assertFalse(self.employee.is_active)

    # H19: Last active admin cannot be removed via profile delete, user update, delete, deactivate, bulk deactivate
    def test_last_active_admin_cannot_delete_own_profile(self):
        self.client.force_login(self.admin)
        resp = self.client.post(reverse('identity:profile_delete'))
        self.assertEqual(resp.status_code, 302)
        self.assertEqual(resp['Location'], reverse('identity:profile'))
        self.admin.refresh_from_db()
        self.assertTrue(self.admin.is_active)
        self.assertIn('_auth_user_id', self.client.session)

    def test_one_of_two_admins_can_delete_own_profile_but_remaining_cannot(self):
        second_admin = User.objects.create_user(
            username='second_admin',
            password='StrongPassword!23',
            role=Role.ADMIN,
            is_active=True,
        )
        self.client.force_login(second_admin)
        resp = self.client.post(reverse('identity:profile_delete'))
        self.assertEqual(resp.status_code, 302)
        second_admin.refresh_from_db()
        self.assertFalse(second_admin.is_active)

        self.client.force_login(self.admin)
        resp2 = self.client.post(reverse('identity:profile_delete'))
        self.assertEqual(resp2.status_code, 302)
        self.assertEqual(resp2['Location'], reverse('identity:profile'))
        self.admin.refresh_from_db()
        self.assertTrue(self.admin.is_active)

    def test_last_active_admin_cannot_lose_role_or_active_flag_in_user_update(self):
        self.client.force_login(self.admin)
        url = reverse('identity:user_update', kwargs={'pk': self.admin.pk})

        # Try changing role to EMPLOYEE
        resp_role = self.client.post(url, {
            'username': self.admin.username,
            'first_name': '',
            'last_name': '',
            'email': '',
            'phone': '',
            'role': Role.EMPLOYEE,
            'department': '',
            'is_active': 'on',
        })
        self.assertEqual(resp_role.status_code, 200)
        self.assertIn('role', resp_role.context['form'].errors)
        self.admin.refresh_from_db()
        self.assertEqual(self.admin.role, Role.ADMIN)
        self.assertTrue(self.admin.is_active)

        # Try unchecking is_active
        resp_inactive = self.client.post(url, {
            'username': self.admin.username,
            'first_name': '',
            'last_name': '',
            'email': '',
            'phone': '',
            'role': Role.ADMIN,
            'department': '',
        })
        self.assertEqual(resp_inactive.status_code, 200)
        self.assertIn('is_active', resp_inactive.context['form'].errors)
        self.admin.refresh_from_db()
        self.assertTrue(self.admin.is_active)

    def test_last_active_admin_protected_on_delete_deactivate_and_bulk_deactivate(self):
        second_admin = User.objects.create_user(
            username='second_admin',
            password='StrongPassword!23',
            role=Role.ADMIN,
            is_active=True,
        )
        self.client.force_login(second_admin)
        # Simulate concurrent deactivation of second_admin so self.admin is the last active admin.
        User.objects.filter(pk=second_admin.pk).update(is_active=False)

        resp_del = self.client.post(reverse('identity:user_delete', kwargs={'pk': self.admin.pk}))
        self.assertEqual(resp_del.status_code, 302)
        self.assertTrue(User.objects.filter(pk=self.admin.pk).exists())

        resp_deact = self.client.post(reverse('identity:user_deactivate', kwargs={'pk': self.admin.pk}))
        self.assertEqual(resp_deact.status_code, 302)
        self.admin.refresh_from_db()
        self.assertTrue(self.admin.is_active)

        resp_bulk = self.client.post(reverse('identity:user_bulk_action'), {
            'action': 'deactivate',
            'user_ids': [str(self.admin.pk)],
        })
        self.assertEqual(resp_bulk.status_code, 302)
        self.admin.refresh_from_db()
        self.assertTrue(self.admin.is_active)

    # H21: Non-numeric user_ids and department filter must not 500
    def test_bulk_action_and_user_list_handle_non_numeric_ids(self):
        self.client.force_login(self.admin)
        bulk_url = reverse('identity:user_bulk_action')

        for bad_ids in (['abc'], ['abc', str(self.employee.pk)], ['999999999999999999999999999'], ['²']):
            resp = self.client.post(bulk_url, {
                'action': 'deactivate',
                'user_ids': bad_ids,
            })
            self.assertEqual(resp.status_code, 302)
            self.employee.refresh_from_db()
            self.assertTrue(self.employee.is_active)

        list_url = reverse('identity:user_list')
        for bad_dept in ('abc', '²', '999999999999999999999999999', '-5'):
            resp = self.client.get(f'{list_url}?department={bad_dept}')
            self.assertEqual(resp.status_code, 200)

    # H14: seed_demo refuses to run when DEBUG is False
    @override_settings(DEBUG=False)
    def test_seed_demo_refuses_when_debug_is_false(self):
        with self.assertRaises(CommandError):
            call_command('seed_demo')
        self.assertFalse(User.objects.filter(username='admin').exists())
