from datetime import timedelta
import tempfile
from pathlib import Path
from unittest.mock import patch

from django.contrib.messages import get_messages
from django.contrib.messages.storage.fallback import FallbackStorage
from django.contrib.sessions.middleware import SessionMiddleware
from django.core.files.uploadedfile import SimpleUploadedFile
from django.db import connection
from django.test import Client, RequestFactory, TestCase, override_settings
from django.urls import reverse
from django.utils import timezone, translation

from identity.models import AuditLog, Role, User
from identity.password_attempts import (
    PASSWORD_ATTEMPT_LIMIT,
    PASSWORD_CHANGE_FAILED_ACTION,
    PROFILE_DELETE_FAILED_ACTION,
)
from identity.views import password_change_view, profile_update_view

from .helpers import _make_image_bytes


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

    def test_password_change_cannot_undo_an_admin_reset(self):
        request = RequestFactory().post(reverse('identity:password_change'), {
            'old_password': 'StrongPassword!23',
            'new_password1': 'DifferentValid!348',
            'new_password2': 'DifferentValid!348',
        })
        request.user = self.user
        SessionMiddleware(lambda r: None).process_request(request)
        request._messages = FallbackStorage(request)
        current = User.objects.get(pk=self.user.pk)
        current.set_password('AlreadyReset!348')
        current.save(update_fields=['password'])
        password_change_view(request)
        self.user.refresh_from_db()
        self.assertEqual(self.user.password, current.password)
        self.assertEqual(
            list(AuditLog.objects.values_list('action', flat=True)),
            [PASSWORD_CHANGE_FAILED_ACTION],
        )

    def test_password_change_only_writes_password_and_preserves_current_session(self):
        self.client.force_login(self.user)
        original = User.save

        def save(instance, *args, **kwargs):
            User.objects.filter(pk=instance.pk).update(role=Role.AGENT, avatar='avatars/new.png')
            return original(instance, *args, **kwargs)

        with patch.object(User, 'save', autospec=True, side_effect=save):
            response = self.client.post(reverse('identity:password_change'), {
                'old_password': 'StrongPassword!23',
                'new_password1': 'DifferentValid!348',
                'new_password2': 'DifferentValid!348',
            })
        self.assertRedirects(response, reverse('identity:profile'))
        self.user.refresh_from_db()
        self.assertTrue(self.user.check_password('DifferentValid!348'))
        self.assertEqual(self.user.role, Role.AGENT)
        self.assertEqual(self.user.avatar.name, 'avatars/new.png')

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

    def test_profile_update_locks_row_and_preserves_concurrent_role_and_active(self):
        self.client.force_login(self.user)
        in_atomic = []
        orig_sfu = User.objects.select_for_update

        def tracked_sfu(*args, **kwargs):
            in_atomic.append((connection.in_atomic_block, kwargs))
            return orig_sfu(*args, **kwargs)

        orig_save = User.save
        seen_update_fields = []

        def tracked_save(instance, *args, **kwargs):
            seen_update_fields.append(set(kwargs['update_fields']) if kwargs.get('update_fields') is not None else None)
            # Simulate a concurrent role and active update right before the write lands.
            User.objects.filter(pk=instance.pk).update(role=Role.MANAGER, is_active=False)
            return orig_save(instance, *args, **kwargs)

        with patch.object(User.objects, 'select_for_update', side_effect=tracked_sfu) as lock, \
                patch.object(User, 'save', autospec=True, side_effect=tracked_save):
            resp = self.client.post(self.url, {
                'first_name': 'Updated',
                'last_name': 'Yilmaz',
                'email': 'ali@example.com',
                'phone': '05551112233',
            })
        self.assertEqual(resp.status_code, 302)
        lock.assert_called_once_with(of=('self',))
        self.assertEqual(in_atomic, [(True, {'of': ('self',)})])
        self.assertEqual(seen_update_fields, [{'first_name', 'last_name', 'email', 'phone'}])
        self.user.refresh_from_db()
        self.assertEqual(self.user.first_name, 'Updated')
        self.assertEqual(self.user.role, Role.MANAGER)
        self.assertFalse(self.user.is_active)

        # Reactivate and verify uploading an avatar adds only avatar to update_fields.
        User.objects.filter(pk=self.user.pk).update(is_active=True, role=Role.EMPLOYEE)
        self.user.refresh_from_db()
        self.client.force_login(self.user)
        seen_update_fields.clear()
        with tempfile.TemporaryDirectory() as media_root, override_settings(MEDIA_ROOT=media_root):
            with patch.object(User, 'save', autospec=True, side_effect=tracked_save):
                resp = self.client.post(self.url, {
                    'first_name': 'WithAvatar',
                    'last_name': 'Yilmaz',
                    'email': 'ali@example.com',
                    'phone': '05551112233',
                    'avatar': SimpleUploadedFile('new.png', _make_image_bytes('PNG'), content_type='image/png'),
                })
            self.assertEqual(resp.status_code, 302)
        self.assertEqual(seen_update_fields, [{'first_name', 'last_name', 'email', 'phone', 'avatar'}])
        self.user.refresh_from_db()
        self.assertEqual(self.user.first_name, 'WithAvatar')
        self.assertEqual(self.user.role, Role.MANAGER)
        self.assertFalse(self.user.is_active)

    def test_user_update_locks_row_and_preserves_concurrent_password_and_avatar(self):
        admin = User.objects.create_user(
            username='upd_lock_admin',
            password='StrongPassword!23',
            role=Role.ADMIN,
        )
        self.client.force_login(admin)
        url = reverse('identity:user_update', kwargs={'pk': self.user.pk})

        # GET must not lock.
        with patch.object(User.objects, 'select_for_update', wraps=User.objects.select_for_update) as get_lock:
            self.assertEqual(self.client.get(url).status_code, 200)
        get_lock.assert_not_called()

        in_atomic = []
        orig_sfu = User.objects.select_for_update

        def tracked_sfu(*args, **kwargs):
            in_atomic.append((connection.in_atomic_block, kwargs))
            return orig_sfu(*args, **kwargs)

        orig_save = User.save
        seen_update_fields = []
        concurrent_pw = 'pbkdf2_sha256$concurrent$hash'
        concurrent_avatar = 'avatars/concurrent.png'

        def tracked_save(instance, *args, **kwargs):
            uf = kwargs.get('update_fields')
            seen_update_fields.append(set(uf) if uf is not None else None)
            User.objects.filter(pk=instance.pk).update(password=concurrent_pw, avatar=concurrent_avatar)
            return orig_save(instance, *args, **kwargs)

        with patch.object(User.objects, 'select_for_update', side_effect=tracked_sfu), \
                patch.object(User, 'save', autospec=True, side_effect=tracked_save):
            resp = self.client.post(url, {
                'username': self.user.username,
                'first_name': 'Promoted',
                'last_name': 'Yilmaz',
                'email': 'ali@example.com',
                'phone': '05551112233',
                'role': Role.ADMIN,
                'department': '',
                'is_active': 'on',
            })
        self.assertEqual(resp.status_code, 302)
        # Both lock_active_admins_and_target and get_object lock inside the transaction.
        self.assertEqual(len(in_atomic), 2)
        self.assertTrue(all(flag and kw == {'of': ('self',), 'no_key': True} for flag, kw in in_atomic))
        self.assertEqual(len(seen_update_fields), 1)
        self.assertIsNotNone(seen_update_fields[0])
        self.assertNotIn('password', seen_update_fields[0])
        self.assertNotIn('avatar', seen_update_fields[0])

        self.user.refresh_from_db()
        self.assertEqual(self.user.first_name, 'Promoted')
        self.assertEqual(self.user.role, Role.ADMIN)
        self.assertTrue(self.user.is_staff)
        self.assertEqual(self.user.password, concurrent_pw)
        self.assertEqual(self.user.avatar.name, concurrent_avatar)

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


class CurrentPasswordAttemptLimitTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.current_pw = 'StrongPassword!23'
        cls.new_pw = 'DifferentValid!348'
        cls.user = User.objects.create_user(
            username='pw_attempt_user',
            password=cls.current_pw,
            role=Role.EMPLOYEE,
        )
        cls.other_user = User.objects.create_user(
            username='pw_attempt_other',
            password=cls.current_pw,
            role=Role.EMPLOYEE,
        )
        cls.change_url = reverse('identity:password_change')
        cls.delete_url = reverse('identity:profile_delete')
        cls.profile_url = reverse('identity:profile')

    def test_sixth_try_with_correct_password_is_refused_in_password_change(self):
        self.client.force_login(self.user)
        wrong_passwords = [f'WrongCurrent!{i}99' for i in range(PASSWORD_ATTEMPT_LIMIT)]

        for wrong_pw in wrong_passwords:
            resp = self.client.post(
                self.change_url,
                {
                    'old_password': wrong_pw,
                    'new_password1': self.new_pw,
                    'new_password2': self.new_pw,
                },
            )
            self.assertRedirects(resp, self.profile_url)

        logs = list(AuditLog.objects.filter(actor=self.user, category=AuditLog.Category.AUTH))
        self.assertEqual(len(logs), PASSWORD_ATTEMPT_LIMIT)
        for entry in logs:
            self.assertEqual(entry.action, PASSWORD_CHANGE_FAILED_ACTION)
            self.assertEqual(entry.target_repr, str(self.user))
            for secret in [self.current_pw, self.new_pw, *wrong_passwords]:
                self.assertNotIn(secret, entry.action)
                self.assertNotIn(secret, entry.target_repr)

        with patch.object(User, 'check_password', autospec=True, wraps=User.check_password) as spy_check:
            sixth_resp = self.client.post(
                self.change_url,
                {
                    'old_password': self.current_pw,
                    'new_password1': self.new_pw,
                    'new_password2': self.new_pw,
                },
            )
        spy_check.assert_not_called()
        self.assertRedirects(sixth_resp, self.profile_url)
        msgs = [m.message for m in get_messages(sixth_resp.wsgi_request)]
        self.assertIn(
            'Çok fazla hatalı şifre denemesi. Lütfen 15 dakika sonra tekrar deneyin.',
            msgs,
        )

        self.user.refresh_from_db()
        self.assertTrue(self.user.is_active)
        self.assertTrue(self.user.check_password(self.current_pw))
        self.assertFalse(self.user.check_password(self.new_pw))
        self.assertEqual(AuditLog.objects.count(), PASSWORD_ATTEMPT_LIMIT)

        with translation.override('en'):
            self.assertEqual(
                translation.gettext(
                    'Çok fazla hatalı şifre denemesi. Lütfen 15 dakika sonra tekrar deneyin.'
                ),
                'Too many failed password attempts. Please try again in 15 minutes.',
            )

    def test_sixth_try_with_correct_password_is_refused_in_profile_delete(self):
        self.client.force_login(self.user)
        wrong_passwords = [f'WrongDelete!{i}88' for i in range(PASSWORD_ATTEMPT_LIMIT)]

        for wrong_pw in wrong_passwords:
            resp = self.client.post(
                self.delete_url,
                {'password': wrong_pw},
            )
            self.assertRedirects(resp, self.profile_url)

        logs = list(AuditLog.objects.filter(actor=self.user, category=AuditLog.Category.AUTH))
        self.assertEqual(len(logs), PASSWORD_ATTEMPT_LIMIT)
        for entry in logs:
            self.assertEqual(entry.action, PROFILE_DELETE_FAILED_ACTION)
            self.assertEqual(entry.target_repr, str(self.user))
            for secret in [self.current_pw, *wrong_passwords]:
                self.assertNotIn(secret, entry.action)
                self.assertNotIn(secret, entry.target_repr)

        with patch.object(User, 'check_password', autospec=True, wraps=User.check_password) as spy_check:
            sixth_resp = self.client.post(
                self.delete_url,
                {'password': self.current_pw},
            )
        spy_check.assert_not_called()
        self.assertRedirects(sixth_resp, self.profile_url)
        msgs = [m.message for m in get_messages(sixth_resp.wsgi_request)]
        self.assertIn(
            'Çok fazla hatalı şifre denemesi. Lütfen 15 dakika sonra tekrar deneyin.',
            msgs,
        )

        self.user.refresh_from_db()
        self.assertTrue(self.user.is_active)
        self.assertTrue(self.user.check_password(self.current_pw))
        self.assertIn('_auth_user_id', self.client.session)
        self.assertEqual(AuditLog.objects.count(), PASSWORD_ATTEMPT_LIMIT)

    def test_attempts_in_both_views_add_up_and_other_user_is_not_affected(self):
        self.client.force_login(self.user)

        for idx in range(3):
            self.client.post(
                self.change_url,
                {
                    'old_password': f'WrongMixChange!{idx}',
                    'new_password1': self.new_pw,
                    'new_password2': self.new_pw,
                },
            )
        for idx in range(2):
            self.client.post(
                self.delete_url,
                {'password': f'WrongMixDelete!{idx}'},
            )

        self.assertEqual(AuditLog.objects.filter(actor=self.user).count(), PASSWORD_ATTEMPT_LIMIT)

        refused_change = self.client.post(
            self.change_url,
            {
                'old_password': self.current_pw,
                'new_password1': self.new_pw,
                'new_password2': self.new_pw,
            },
        )
        self.assertRedirects(refused_change, self.profile_url)
        refused_delete = self.client.post(self.delete_url, {'password': self.current_pw})
        self.assertRedirects(refused_delete, self.profile_url)

        self.user.refresh_from_db()
        self.assertTrue(self.user.is_active)
        self.assertTrue(self.user.check_password(self.current_pw))
        self.assertEqual(AuditLog.objects.filter(actor=self.user).count(), PASSWORD_ATTEMPT_LIMIT)

        other_client = Client()
        other_client.force_login(self.other_user)
        ok_change = other_client.post(
            self.change_url,
            {
                'old_password': self.current_pw,
                'new_password1': self.new_pw,
                'new_password2': self.new_pw,
            },
        )
        self.assertRedirects(ok_change, self.profile_url)
        self.other_user.refresh_from_db()
        self.assertTrue(self.other_user.check_password(self.new_pw))

        ok_delete = other_client.post(self.delete_url, {'password': self.new_pw})
        self.assertEqual(ok_delete.status_code, 302)
        self.assertEqual(ok_delete['Location'], reverse('identity:login'))
        self.other_user.refresh_from_db()
        self.assertFalse(self.other_user.is_active)

    def test_attempts_older_than_fifteen_minutes_do_not_count(self):
        self.client.force_login(self.user)
        for idx in range(3):
            self.client.post(
                self.change_url,
                {
                    'old_password': f'OldAttempt!{idx}',
                    'new_password1': self.new_pw,
                    'new_password2': self.new_pw,
                },
            )
        for idx in range(2):
            self.client.post(self.delete_url, {'password': f'OldDelete!{idx}'})

        self.assertEqual(AuditLog.objects.filter(actor=self.user).count(), PASSWORD_ATTEMPT_LIMIT)

        oldest_pk = AuditLog.objects.filter(actor=self.user).order_by('pk').values_list('pk', flat=True).first()
        AuditLog.objects.filter(pk=oldest_pk).update(
            created_at=timezone.now() - timedelta(minutes=15, seconds=1),
        )

        change_resp = self.client.post(
            self.change_url,
            {
                'old_password': self.current_pw,
                'new_password1': self.new_pw,
                'new_password2': self.new_pw,
            },
        )
        self.assertRedirects(change_resp, self.profile_url)
        self.user.refresh_from_db()
        self.assertTrue(self.user.check_password(self.new_pw))

        # One more wrong attempt brings recent failures back to 5; aging all of them unblocks delete.
        self.client.post(self.delete_url, {'password': 'WrongAgain!99'})
        blocked_delete = self.client.post(self.delete_url, {'password': self.new_pw})
        self.assertRedirects(blocked_delete, self.profile_url)
        self.user.refresh_from_db()
        self.assertTrue(self.user.is_active)

        AuditLog.objects.filter(actor=self.user).update(
            created_at=timezone.now() - timedelta(minutes=16),
        )
        delete_resp = self.client.post(self.delete_url, {'password': self.new_pw})
        self.assertEqual(delete_resp.status_code, 302)
        self.assertEqual(delete_resp['Location'], reverse('identity:login'))
        self.user.refresh_from_db()
        self.assertFalse(self.user.is_active)

    def test_empty_and_weak_or_mismatching_new_passwords_do_not_count(self):
        self.client.force_login(self.user)

        for _ in range(PASSWORD_ATTEMPT_LIMIT + 1):
            self.client.post(
                self.change_url,
                {
                    'old_password': '',
                    'new_password1': self.new_pw,
                    'new_password2': self.new_pw,
                },
            )
            self.client.post(self.delete_url, {'password': ''})
            self.client.post(self.delete_url, {})
            self.client.post(
                self.change_url,
                {
                    'old_password': self.current_pw,
                    'new_password1': '12345678',
                    'new_password2': '12345678',
                },
            )
            self.client.post(
                self.change_url,
                {
                    'old_password': self.current_pw,
                    'new_password1': self.new_pw,
                    'new_password2': 'MismatchValid!999',
                },
            )

        self.assertFalse(AuditLog.objects.exists())

        ok_resp = self.client.post(
            self.change_url,
            {
                'old_password': self.current_pw,
                'new_password1': self.new_pw,
                'new_password2': self.new_pw,
            },
        )
        self.assertRedirects(ok_resp, self.profile_url)
        self.user.refresh_from_db()
        self.assertTrue(self.user.check_password(self.new_pw))

    def test_under_limit_correct_password_still_works_in_both_views(self):
        self.client.force_login(self.user)
        for idx in range(PASSWORD_ATTEMPT_LIMIT - 1):
            if idx % 2 == 0:
                self.client.post(
                    self.change_url,
                    {
                        'old_password': f'UnderLimit!{idx}',
                        'new_password1': self.new_pw,
                        'new_password2': self.new_pw,
                    },
                )
            else:
                self.client.post(self.delete_url, {'password': f'UnderLimit!{idx}'})

        self.assertEqual(AuditLog.objects.filter(actor=self.user).count(), PASSWORD_ATTEMPT_LIMIT - 1)
        change_resp = self.client.post(
            self.change_url,
            {
                'old_password': self.current_pw,
                'new_password1': self.new_pw,
                'new_password2': self.new_pw,
            },
        )
        self.assertRedirects(change_resp, self.profile_url)
        self.user.refresh_from_db()
        self.assertTrue(self.user.check_password(self.new_pw))

        self.client.force_login(self.other_user)
        for idx in range(PASSWORD_ATTEMPT_LIMIT - 1):
            self.client.post(self.delete_url, {'password': f'OtherUnderLimit!{idx}'})

        self.assertEqual(
            AuditLog.objects.filter(actor=self.other_user).count(),
            PASSWORD_ATTEMPT_LIMIT - 1,
        )
        delete_resp = self.client.post(self.delete_url, {'password': self.current_pw})
        self.assertEqual(delete_resp.status_code, 302)
        self.assertEqual(delete_resp['Location'], reverse('identity:login'))
        self.other_user.refresh_from_db()
        self.assertFalse(self.other_user.is_active)

    def _wrong_attempts(self, client, **extra):
        for idx in range(PASSWORD_ATTEMPT_LIMIT):
            client.post(self.delete_url, {'password': f'WrongOwner!{idx}'}, **extra)

    def _change_password(self, client, **extra):
        client.post(
            self.change_url,
            {
                'old_password': self.current_pw,
                'new_password1': self.new_pw,
                'new_password2': self.new_pw,
            },
            **extra,
        )
        self.user.refresh_from_db()
        return self.user.check_password(self.new_pw)

    def test_attempts_from_another_address_do_not_block_the_owner(self):
        stolen = Client()
        stolen.force_login(self.user)
        self.client.force_login(self.user)
        self._wrong_attempts(stolen, REMOTE_ADDR='198.51.100.7')

        self.assertFalse(self._change_password(stolen, REMOTE_ADDR='198.51.100.7'))
        self.assertTrue(self._change_password(self.client, REMOTE_ADDR='203.0.113.9'))

    def test_logging_in_again_starts_a_new_count(self):
        self.client.force_login(self.user)
        self._wrong_attempts(self.client)
        self.assertFalse(self._change_password(self.client))

        self.client.logout()
        self.client.post(
            reverse('identity:login'), {'username': self.user.username, 'password': self.current_pw},
        )
        self.assertTrue(self._change_password(self.client))
