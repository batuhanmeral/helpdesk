import importlib
import io
import os
import re
import subprocess
import sys
import tempfile
from pathlib import Path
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
from django.http import HttpResponseNotFound
from django.test import RequestFactory, TestCase, override_settings
from django.urls import clear_url_caches, reverse
from django.utils import timezone

import config.urls as config_urls
from departments.models import Category, Department
from identity.audit import _client_ip
from identity.models import AuditLog, Role, User
from identity.views import (
    RegisterForm,
    UserCreateForm,
    _build_user_resolution_stats,
    profile_update_view,
)
from notifications.models import Notification
from tickets.models import Status, Ticket, TicketActionType, TicketHistory


def _make_image_bytes(fmt='PNG', size=(16, 16)):
    buf = io.BytesIO()
    img = Image.new('RGB', size, color=(37, 99, 235))
    img.save(buf, format=fmt)
    return buf.getvalue()


class ProfileUpdateTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.user = User.objects.create_user(
            username='emp1',
            password='StrongPassword!23',
            first_name='Ali',
            last_name='Yilmaz',
            email='ali@example.com',
            phone='05551112233',
            role=Role.EMPLOYEE,
        )
        cls.url = reverse('identity:profile_update')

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

    def test_profile_update_without_new_avatar_succeeds_when_stored_avatar_missing_on_disk(self):
        self.client.force_login(self.user)
        with tempfile.TemporaryDirectory() as media_root, override_settings(MEDIA_ROOT=media_root):
            self.user.avatar.save(
                'gone.png', SimpleUploadedFile('gone.png', _make_image_bytes('PNG')), save=True,
            )
            stored_name = self.user.avatar.name
            self.user.avatar.storage.delete(stored_name)

            resp = self.client.post(self.url, {
                'first_name': 'Veli',
                'last_name': 'Yilmaz',
                'email': 'ali@example.com',
                'phone': '05551112233',
            })
            self.assertEqual(resp.status_code, 302)
            self.user.refresh_from_db()
            self.assertEqual(self.user.first_name, 'Veli')
            self.assertEqual(self.user.avatar.name, stored_name)

    def test_profile_update_without_new_avatar_succeeds_with_legacy_disallowed_avatar(self):
        self.client.force_login(self.user)
        with tempfile.TemporaryDirectory() as media_root, override_settings(MEDIA_ROOT=media_root):
            avatars_dir = Path(media_root) / 'avatars'
            avatars_dir.mkdir(parents=True, exist_ok=True)
            (avatars_dir / 'legacy.gif').write_bytes(_make_image_bytes('GIF'))
            User.objects.filter(pk=self.user.pk).update(avatar='avatars/legacy.gif')

            resp = self.client.post(self.url, {
                'first_name': 'Can',
                'last_name': 'Yilmaz',
                'email': 'ali@example.com',
                'phone': '05551112233',
            })
            self.assertEqual(resp.status_code, 302)
            self.user.refresh_from_db()
            self.assertEqual(self.user.first_name, 'Can')
            self.assertEqual(self.user.avatar.name, 'avatars/legacy.gif')

    def test_profile_update_ignores_crafted_avatar_clear_post(self):
        self.client.force_login(self.user)
        with tempfile.TemporaryDirectory() as media_root, override_settings(MEDIA_ROOT=media_root):
            self.user.avatar.save(
                'keep.png', SimpleUploadedFile('keep.png', _make_image_bytes('PNG')), save=True,
            )
            stored_name = self.user.avatar.name

            resp = self.client.post(self.url, {
                'first_name': 'Deniz',
                'last_name': 'Yilmaz',
                'email': 'ali@example.com',
                'phone': '05551112233',
                'avatar-clear': 'on',
            })
            self.assertEqual(resp.status_code, 302)
            self.user.refresh_from_db()
            self.assertEqual(self.user.first_name, 'Deniz')
            self.assertEqual(self.user.avatar.name, stored_name)

    def test_admin_user_update_succeeds_with_missing_or_legacy_avatar(self):
        admin = User.objects.create_user(
            username='avatar_admin_upd',
            password='StrongPassword!23',
            role=Role.ADMIN,
        )
        self.client.force_login(admin)
        url = reverse('identity:user_update', kwargs={'pk': self.user.pk})

        with tempfile.TemporaryDirectory() as media_root, override_settings(MEDIA_ROOT=media_root):
            User.objects.filter(pk=self.user.pk).update(avatar='avatars/missing_file.png')
            resp = self.client.post(url, {
                'username': self.user.username,
                'first_name': 'AdminEdit1',
                'last_name': 'Yilmaz',
                'email': 'ali@example.com',
                'phone': '05551112233',
                'role': Role.EMPLOYEE,
                'department': '',
                'is_active': 'on',
            })
            self.assertEqual(resp.status_code, 302)
            self.user.refresh_from_db()
            self.assertEqual(self.user.first_name, 'AdminEdit1')
            self.assertEqual(self.user.avatar.name, 'avatars/missing_file.png')

            avatars_dir = Path(media_root) / 'avatars'
            avatars_dir.mkdir(parents=True, exist_ok=True)
            (avatars_dir / 'old.gif').write_bytes(_make_image_bytes('GIF'))
            User.objects.filter(pk=self.user.pk).update(avatar='avatars/old.gif')
            resp2 = self.client.post(url, {
                'username': self.user.username,
                'first_name': 'AdminEdit2',
                'last_name': 'Yilmaz',
                'email': 'ali@example.com',
                'phone': '05551112233',
                'role': Role.EMPLOYEE,
                'department': '',
                'is_active': 'on',
            })
            self.assertEqual(resp2.status_code, 302)
            self.user.refresh_from_db()
            self.assertEqual(self.user.first_name, 'AdminEdit2')
            self.assertEqual(self.user.avatar.name, 'avatars/old.gif')


class LoginLogoutAndSecurityTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.active_user = User.objects.create_user(
            username='active_user',
            password='StrongPassword!23',
            role=Role.EMPLOYEE,
            is_active=True,
        )
        cls.inactive_user = User.objects.create_user(
            username='pending_user',
            password='StrongPassword!23',
            role=Role.EMPLOYEE,
            is_active=False,
        )
        cls.login_url = reverse('identity:login')
        cls.logout_url = reverse('identity:logout')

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


class ClientIpAtomicityLastAdminAndSeedTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.admin = User.objects.create_user(
            username='sole_admin',
            password='StrongPassword!23',
            role=Role.ADMIN,
            is_active=True,
        )
        cls.employee = User.objects.create_user(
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

    def test_client_ip_walks_multiple_trusted_proxies_right_to_left(self):
        factory = RequestFactory()
        proxies = {'10.0.0.1', '10.0.0.2', '10.0.0.3'}
        with override_settings(TRUSTED_PROXIES=proxies):
            req = factory.get(
                '/',
                REMOTE_ADDR='10.0.0.1',
                HTTP_X_FORWARDED_FOR='198.51.100.9, 203.0.113.5, 10.0.0.3, 10.0.0.2',
            )
            self.assertEqual(_client_ip(req), '203.0.113.5')

            # Spoofed invalid entry to the left of the first untrusted IP is never reached.
            req_left_junk = factory.get(
                '/',
                REMOTE_ADDR='10.0.0.1',
                HTTP_X_FORWARDED_FOR='not-an-ip, 203.0.113.5, 10.0.0.2',
            )
            self.assertEqual(_client_ip(req_left_junk), '203.0.113.5')

            # Invalid entry reached while skipping trusted proxies gives None.
            req_mid_junk = factory.get(
                '/',
                REMOTE_ADDR='10.0.0.1',
                HTTP_X_FORWARDED_FOR='203.0.113.5, not-an-ip, 10.0.0.2',
            )
            self.assertIsNone(_client_ip(req_mid_junk))

            # If all XFF entries are trusted, use the leftmost.
            req_all_trusted = factory.get(
                '/',
                REMOTE_ADDR='10.0.0.1',
                HTTP_X_FORWARDED_FOR='10.0.0.3, 10.0.0.2',
            )
            self.assertEqual(_client_ip(req_all_trusted), '10.0.0.3')

            # Untrusted REMOTE_ADDR ignores XFF even if XFF lists trusted proxies.
            req_untrusted_remote = factory.get(
                '/',
                REMOTE_ADDR='198.51.100.1',
                HTTP_X_FORWARDED_FOR='203.0.113.5, 10.0.0.2',
            )
            self.assertEqual(_client_ip(req_untrusted_remote), '198.51.100.1')

    def test_client_ip_compares_parsed_ipv6_addresses_not_strings(self):
        factory = RequestFactory()
        with override_settings(TRUSTED_PROXIES={'2001:0db8::1', '2001:db8:0:0::2'}):
            req = factory.get(
                '/',
                REMOTE_ADDR='2001:DB8:0000::1',
                HTTP_X_FORWARDED_FOR='198.51.100.7, 2001:0DB8::2',
            )
            self.assertEqual(_client_ip(req), '198.51.100.7')

            req_all_trusted = factory.get(
                '/',
                REMOTE_ADDR='2001:0db8:0:0:0:0:0:1',
                HTTP_X_FORWARDED_FOR='2001:0DB8:0::2',
            )
            self.assertEqual(_client_ip(req_all_trusted), '2001:db8::2')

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


class ProductionDefaultsStaticAndSriTests(TestCase):
    # H8: DEBUG defaults to False and enables HTTPS/cookie security when unset
    def test_debug_defaults_to_false_and_enables_production_security_when_unset(self):
        env = os.environ.copy()
        env.pop('DEBUG', None)
        env.pop('SECURE_SSL_REDIRECT', None)
        env.pop('SECURE_HSTS_SECONDS', None)
        env['SECRET_KEY'] = 'test-only-production-default-check'
        pythonpath_entries = [str(settings.BASE_DIR)] + [p for p in sys.path if p]
        env['PYTHONPATH'] = os.pathsep.join(pythonpath_entries)

        code = (
            'import json, config.settings as s; '
            'print(json.dumps({'
            '"DEBUG": s.DEBUG, '
            '"SECURE_SSL_REDIRECT": getattr(s, "SECURE_SSL_REDIRECT", False), '
            '"SESSION_COOKIE_SECURE": getattr(s, "SESSION_COOKIE_SECURE", False), '
            '"CSRF_COOKIE_SECURE": getattr(s, "CSRF_COOKIE_SECURE", False), '
            '"SECURE_HSTS_SECONDS": getattr(s, "SECURE_HSTS_SECONDS", 0), '
            '"SECURE_HSTS_INCLUDE_SUBDOMAINS": getattr(s, "SECURE_HSTS_INCLUDE_SUBDOMAINS", False), '
            '"SECURE_HSTS_PRELOAD": getattr(s, "SECURE_HSTS_PRELOAD", False)'
            '}))'
        )
        # Run outside BASE_DIR so load_dotenv() cannot read a local .env file.
        with tempfile.TemporaryDirectory() as empty_cwd:
            result = subprocess.run(
                [sys.executable, '-c', code],
                cwd=empty_cwd,
                env=env,
                capture_output=True,
                text=True,
                check=True,
            )
        import json
        data = json.loads(result.stdout.strip())
        self.assertIs(data['DEBUG'], False)
        self.assertIs(data['SECURE_SSL_REDIRECT'], True)
        self.assertIs(data['SESSION_COOKIE_SECURE'], True)
        self.assertIs(data['CSRF_COOKIE_SECURE'], True)
        self.assertEqual(data['SECURE_HSTS_SECONDS'], 31536000)
        self.assertIs(data['SECURE_HSTS_INCLUDE_SUBDOMAINS'], True)
        self.assertIs(data['SECURE_HSTS_PRELOAD'], True)

    # WhiteNoise configuration and non-media serving
    def test_whitenoise_middleware_order_and_storage_backend(self):
        mw = settings.MIDDLEWARE
        sec_idx = mw.index('django.middleware.security.SecurityMiddleware')
        self.assertEqual(mw[sec_idx + 1], 'whitenoise.middleware.WhiteNoiseMiddleware')
        self.assertEqual(
            settings.STORAGES['staticfiles']['BACKEND'],
            'whitenoise.storage.CompressedStaticFilesStorage',
        )
        self.assertEqual(
            settings.STORAGES['default']['BACKEND'],
            'django.core.files.storage.FileSystemStorage',
        )
        self.assertFalse(hasattr(settings, 'WHITENOISE_ROOT'))

    def test_whitenoise_serves_collected_static_and_blocks_media_when_debug_false(self):
        from whitenoise.middleware import WhiteNoiseMiddleware

        with tempfile.TemporaryDirectory() as tmpdir:
            static_root = os.path.join(tmpdir, 'staticfiles')
            media_root = os.path.join(tmpdir, 'media')
            os.makedirs(media_root)
            secret_media = Path(media_root) / 'private.txt'
            secret_media.write_text('top-secret', encoding='utf-8')

            with override_settings(
                DEBUG=False,
                STATIC_ROOT=static_root,
                MEDIA_ROOT=media_root,
            ):
                call_command('collectstatic', '--noinput', verbosity=0)
                mw = WhiteNoiseMiddleware(get_response=lambda req: HttpResponseNotFound())
                factory = RequestFactory()

                static_req = factory.get('/static/css/style.css')
                static_resp = mw(static_req)
                self.assertEqual(static_resp.status_code, 200)
                static_resp.close()

                media_req = factory.get('/media/private.txt')
                media_resp = mw(media_req)
                self.assertEqual(media_resp.status_code, 404)

    # H13: SRI attributes on all cdn.jsdelivr.net bootstrap and bootstrap-icons tags
    def test_jsdelivr_cdn_tags_have_sha384_integrity_and_crossorigin(self):
        expected_hashes = {
            'https://cdn.jsdelivr.net/npm/bootstrap@5.3.3/dist/css/bootstrap.min.css': (
                'sha384-QWTKZyjpPEjISv5WaRU9OFeRpok6YctnYmDr5pNlyT2bRjXh0JMhjY6hW+ALEwIH'
            ),
            'https://cdn.jsdelivr.net/npm/bootstrap-icons@1.11.3/font/bootstrap-icons.min.css': (
                'sha384-XGjxtQfXaH2tnPFa9x+ruJTuLE3Aa6LhHSWRr1XeTyhezb4abCG4ccI5AkVDxqC+'
            ),
            'https://cdn.jsdelivr.net/npm/bootstrap@5.3.3/dist/js/bootstrap.bundle.min.js': (
                'sha384-YvpcrYf0tY3lHB60NNkmXc5s9fDVZLESaAA55NDzOxhy9GkcIdslK1eN7N6jIeHz'
            ),
        }
        template_dirs = [
            Path(settings.BASE_DIR) / 'templates',
            Path(settings.BASE_DIR) / 'identity' / 'templates',
        ]
        tag_re = re.compile(r'<(?:link|script)\b[^>]*>', re.IGNORECASE)
        url_re = re.compile(r'(?:href|src)="(https://[^"]+)"')
        integrity_re = re.compile(r'integrity="([^"]+)"')
        crossorigin_re = re.compile(r'crossorigin="([^"]+)"')

        found_jsdelivr = 0
        for root in template_dirs:
            for html_file in sorted(root.rglob('*.html')):
                content = html_file.read_text(encoding='utf-8')
                for match in tag_re.finditer(content):
                    tag = match.group(0)
                    url_match = url_re.search(tag)
                    if not url_match:
                        continue
                    url = url_match.group(1)
                    if url.startswith('https://cdn.jsdelivr.net/'):
                        found_jsdelivr += 1
                        self.assertIn(url, expected_hashes, f'Unexpected jsdelivr URL in {html_file}: {url}')
                        integ = integrity_re.search(tag)
                        self.assertIsNotNone(integ, f'Missing integrity in {html_file}: {tag}')
                        self.assertEqual(integ.group(1), expected_hashes[url])
                        cross = crossorigin_re.search(tag)
                        self.assertIsNotNone(cross, f'Missing crossorigin in {html_file}: {tag}')
                        self.assertEqual(cross.group(1), 'anonymous')
                    elif 'fonts.googleapis.com' in url:
                        self.assertIsNone(
                            integrity_re.search(tag),
                            f'Google Fonts CSS must not have integrity in {html_file}',
                        )

        self.assertEqual(found_jsdelivr, 11)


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

        solved_b, _ = _build_user_resolution_stats(self.agent_b)
        self.assertEqual(len(solved_b), 1)
        self.assertTrue(solved_b[0]['is_success'])

        solved_a, _ = _build_user_resolution_stats(self.agent_a)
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

        solved, _ = _build_user_resolution_stats(self.agent_a)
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

        solved, _ = _build_user_resolution_stats(self.agent_a)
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

        solved, _ = _build_user_resolution_stats(self.agent_a)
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

        solved, _ = _build_user_resolution_stats(self.agent_a)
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
            solved, _ = _build_user_resolution_stats(self.agent_a)
        self.assertEqual(len(solved), 5)
        self.assertTrue(all(entry['is_success'] for entry in solved))


class UserAvatarAndMediaServingTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.owner = User.objects.create_user(
            username='avatar_owner',
            password='StrongPassword!23',
            first_name='Deniz',
            last_name='Aydin',
            email='deniz@example.com',
            role=Role.EMPLOYEE,
        )
        cls.viewer = User.objects.create_user(
            username='avatar_viewer',
            password='StrongPassword!23',
            role=Role.EMPLOYEE,
        )
        cls.admin = User.objects.create_user(
            username='avatar_admin',
            password='StrongPassword!23',
            role=Role.ADMIN,
        )
        cls.avatar_url = reverse('identity:user_avatar', kwargs={'pk': cls.owner.pk})

    def test_logged_in_user_gets_avatar_with_expected_content_type_and_headers(self):
        cases = (
            ('photo.png', 'PNG', 'image/png'),
            ('photo.jpg', 'JPEG', 'image/jpeg'),
            ('photo.jpeg', 'JPEG', 'image/jpeg'),
            ('photo.webp', 'WEBP', 'image/webp'),
        )
        with tempfile.TemporaryDirectory() as media_root, override_settings(MEDIA_ROOT=media_root):
            for filename, fmt, expected_type in cases:
                payload = _make_image_bytes(fmt)
                self.owner.avatar.save(filename, SimpleUploadedFile(filename, payload), save=True)
                for requester in (self.owner, self.viewer):
                    with self.subTest(filename=filename, requester=requester.username):
                        self.client.force_login(requester)
                        resp = self.client.get(self.avatar_url)
                        self.assertEqual(resp.status_code, 200)
                        self.assertEqual(b''.join(resp.streaming_content), payload)
                        self.assertEqual(resp.headers['Content-Type'], expected_type)
                        self.assertEqual(resp.headers['X-Content-Type-Options'], 'nosniff')
                        cache_control = resp.headers.get('Cache-Control', '')
                        self.assertIn('private', cache_control)
                        self.assertRegex(cache_control, r'max-age=[1-9]\d*')
                        self.assertFalse(
                            resp.headers.get('Content-Disposition', '').startswith('attachment'),
                        )

    def test_anonymous_user_is_redirected_to_login(self):
        with tempfile.TemporaryDirectory() as media_root, override_settings(MEDIA_ROOT=media_root):
            self.owner.avatar.save(
                'photo.png', SimpleUploadedFile('photo.png', _make_image_bytes('PNG')), save=True,
            )
            before = User.objects.filter(pk=self.owner.pk).values().get()
            self.client.logout()
            resp = self.client.get(self.avatar_url)
            self.assertEqual(resp.status_code, 302)
            self.assertIn(reverse('identity:login'), resp['Location'])
            self.assertEqual(User.objects.filter(pk=self.owner.pk).values().get(), before)

    def test_avatar_view_rejects_post(self):
        with tempfile.TemporaryDirectory() as media_root, override_settings(MEDIA_ROOT=media_root):
            self.owner.avatar.save(
                'photo.png', SimpleUploadedFile('photo.png', _make_image_bytes('PNG')), save=True,
            )
            self.client.force_login(self.owner)
            self.assertEqual(self.client.post(self.avatar_url).status_code, 405)

    def test_no_avatar_missing_file_and_unknown_user_return_404(self):
        self.client.force_login(self.viewer)
        self.assertEqual(self.client.get(self.avatar_url).status_code, 404)
        self.assertEqual(
            self.client.get(reverse('identity:user_avatar', kwargs={'pk': 999999})).status_code,
            404,
        )

        with tempfile.TemporaryDirectory() as media_root, override_settings(MEDIA_ROOT=media_root):
            self.owner.avatar.save(
                'gone.png', SimpleUploadedFile('gone.png', _make_image_bytes('PNG')), save=True,
            )
            self.owner.avatar.storage.delete(self.owner.avatar.name)
            self.assertEqual(self.client.get(self.avatar_url).status_code, 404)

    def test_stored_html_and_non_raster_avatars_return_404(self):
        self.client.force_login(self.viewer)
        with tempfile.TemporaryDirectory() as media_root, override_settings(MEDIA_ROOT=media_root):
            avatars_dir = Path(media_root) / 'avatars'
            avatars_dir.mkdir(parents=True, exist_ok=True)
            for name, content in (
                ('legacy.html', b'<script>alert(1)</script>'),
                ('legacy.svg', b'<svg xmlns="http://www.w3.org/2000/svg"></svg>'),
                ('legacy.gif', _make_image_bytes('GIF')),
            ):
                (avatars_dir / name).write_bytes(content)
                User.objects.filter(pk=self.owner.pk).update(avatar=f'avatars/{name}')
                before = User.objects.filter(pk=self.owner.pk).values().get()
                with self.subTest(name=name):
                    resp = self.client.get(self.avatar_url)
                    self.assertEqual(resp.status_code, 404)
                    self.assertEqual(User.objects.filter(pk=self.owner.pk).values().get(), before)

    def test_media_url_returns_404_also_with_debug_true(self):
        with tempfile.TemporaryDirectory() as media_root:
            avatars_dir = Path(media_root) / 'avatars'
            avatars_dir.mkdir(parents=True, exist_ok=True)
            (avatars_dir / 'public_check.png').write_bytes(_make_image_bytes('PNG'))
            media_path = f'{settings.MEDIA_URL}avatars/public_check.png'

            try:
                with override_settings(DEBUG=True, MEDIA_ROOT=media_root):
                    importlib.reload(config_urls)
                    clear_url_caches()
                    self.client.logout()
                    self.assertEqual(self.client.get(media_path).status_code, 404)
                    self.client.force_login(self.admin)
                    self.assertEqual(self.client.get(media_path).status_code, 404)
            finally:
                importlib.reload(config_urls)
                clear_url_caches()

    def test_profile_and_user_detail_pages_have_no_media_links(self):
        with tempfile.TemporaryDirectory() as media_root, override_settings(MEDIA_ROOT=media_root):
            self.owner.avatar.save(
                'pic.png', SimpleUploadedFile('pic.png', _make_image_bytes('PNG')), save=True,
            )
            self.owner.refresh_from_db()
            expected_src = f'{self.avatar_url}?v={self.owner.avatar_cache_key}'

            self.client.force_login(self.owner)
            profile_resp = self.client.get(reverse('identity:profile'))
            self.assertEqual(profile_resp.status_code, 200)
            self.assertNotContains(profile_resp, '/media/')
            self.assertContains(profile_resp, expected_src, count=2)

            self.client.force_login(self.admin)
            detail_resp = self.client.get(
                reverse('identity:user_detail', kwargs={'pk': self.owner.pk}),
            )
            self.assertEqual(detail_resp.status_code, 200)
            self.assertNotContains(detail_resp, '/media/')
            self.assertContains(detail_resp, expected_src, count=1)

    def test_new_avatar_upload_updates_profile_url_immediately(self):
        profile_url = reverse('identity:profile')
        update_url = reverse('identity:profile_update')
        self.client.force_login(self.owner)

        with tempfile.TemporaryDirectory() as media_root, override_settings(MEDIA_ROOT=media_root):
            first_bytes = _make_image_bytes('PNG', size=(16, 16))
            second_bytes = _make_image_bytes('PNG', size=(24, 24))

            resp1 = self.client.post(update_url, {
                'first_name': 'Deniz',
                'last_name': 'Aydin',
                'email': 'deniz@example.com',
                'phone': '',
                'avatar': SimpleUploadedFile('same.png', first_bytes, content_type='image/png'),
            })
            self.assertEqual(resp1.status_code, 302)
            html1 = self.client.get(profile_url).content.decode()
            match1 = re.search(rf'{re.escape(self.avatar_url)}\?v=[0-9a-f]+', html1)
            self.assertIsNotNone(match1)
            src1 = match1.group(0)

            resp2 = self.client.post(update_url, {
                'first_name': 'Deniz',
                'last_name': 'Aydin',
                'email': 'deniz@example.com',
                'phone': '',
                'avatar': SimpleUploadedFile('same.png', second_bytes, content_type='image/png'),
            })
            self.assertEqual(resp2.status_code, 302)
            html2 = self.client.get(profile_url).content.decode()
            match2 = re.search(rf'{re.escape(self.avatar_url)}\?v=[0-9a-f]+', html2)
            self.assertIsNotNone(match2)
            src2 = match2.group(0)

            self.assertNotEqual(src1, src2)
            img_resp = self.client.get(src2)
            self.assertEqual(img_resp.status_code, 200)
            self.assertEqual(b''.join(img_resp.streaming_content), second_bytes)
