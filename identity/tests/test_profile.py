import tempfile
from pathlib import Path
from unittest.mock import patch

from django.contrib.messages import get_messages
from django.contrib.messages.storage.fallback import FallbackStorage
from django.contrib.sessions.middleware import SessionMiddleware
from django.core.files.uploadedfile import SimpleUploadedFile
from django.db import connection
from django.test import RequestFactory, TestCase, override_settings
from django.urls import reverse

from identity.models import AuditLog, Role, User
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
        self.assertFalse(AuditLog.objects.exists())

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
