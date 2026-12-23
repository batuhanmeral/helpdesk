import importlib
import re
import tempfile
from pathlib import Path
from unittest.mock import patch

from django.conf import settings
from django.core.files.uploadedfile import SimpleUploadedFile
from django.db import transaction
from django.http import HttpResponse
from django.test import TestCase, override_settings
from django.urls import clear_url_caches, reverse

from config.middleware import NeverCacheMiddleware
import config.urls as config_urls
from identity.models import Role, User

from .helpers import _make_image_bytes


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

    def test_failed_avatar_storage_write_preserves_previous_file(self):
        self.client.force_login(self.owner)
        with tempfile.TemporaryDirectory() as root, override_settings(MEDIA_ROOT=root):
            self.owner.avatar.save('first.png', SimpleUploadedFile('first.png', _make_image_bytes('PNG')))
            previous = self.owner.avatar.name
            storage = self.owner.avatar.storage
            with self.captureOnCommitCallbacks(execute=True), patch.object(storage, 'save', side_effect=OSError):
                with self.assertRaises(OSError):
                    self.client.post(reverse('identity:profile_update'), {
                        'avatar': SimpleUploadedFile('new.png', _make_image_bytes('PNG'), content_type='image/png'),
                    })
            self.owner.refresh_from_db()
            self.assertEqual(self.owner.avatar.name, previous)
            self.assertTrue(storage.exists(previous))

    def test_replacing_avatar_deletes_old_file_on_commit_unless_shared(self):
        update_url = reverse('identity:profile_update')
        self.client.force_login(self.owner)

        with tempfile.TemporaryDirectory() as media_root, override_settings(MEDIA_ROOT=media_root):
            self.owner.avatar.save(
                'first.png', SimpleUploadedFile('first.png', _make_image_bytes('PNG')), save=True,
            )
            old_name = self.owner.avatar.name
            storage = self.owner.avatar.storage
            self.assertTrue(storage.exists(old_name))

            with self.captureOnCommitCallbacks(execute=True):
                resp = self.client.post(update_url, {
                    'first_name': 'Deniz',
                    'last_name': 'Aydin',
                    'email': 'deniz@example.com',
                    'phone': '',
                    'avatar': SimpleUploadedFile('second.png', _make_image_bytes('PNG', size=(24, 24)), content_type='image/png'),
                })
                self.assertEqual(resp.status_code, 302)
                # File waits for commit.
                self.assertTrue(storage.exists(old_name))

            self.assertFalse(storage.exists(old_name))
            self.owner.refresh_from_db()
            second_name = self.owner.avatar.name
            self.assertTrue(storage.exists(second_name))

            # Rollback must keep the old file.
            with self.captureOnCommitCallbacks(execute=True):
                with transaction.atomic():
                    self.client.post(update_url, {
                        'first_name': 'Deniz',
                        'last_name': 'Aydin',
                        'email': 'deniz@example.com',
                        'phone': '',
                        'avatar': SimpleUploadedFile('rolled.png', _make_image_bytes('PNG', size=(20, 20)), content_type='image/png'),
                    })
                    transaction.set_rollback(True)
            self.assertTrue(storage.exists(second_name))

            # Shared file referenced by another user must NOT be deleted.
            User.objects.filter(pk=self.viewer.pk).update(avatar=second_name)
            with self.captureOnCommitCallbacks(execute=True):
                resp = self.client.post(update_url, {
                    'first_name': 'Deniz',
                    'last_name': 'Aydin',
                    'email': 'deniz@example.com',
                    'phone': '',
                    'avatar': SimpleUploadedFile('third.png', _make_image_bytes('PNG', size=(32, 32)), content_type='image/png'),
                })
                self.assertEqual(resp.status_code, 302)
            self.assertTrue(storage.exists(second_name))

    def test_deleting_user_deletes_avatar_on_commit_unless_shared(self):
        self.client.force_login(self.admin)

        with tempfile.TemporaryDirectory() as media_root, override_settings(MEDIA_ROOT=media_root):
            doomed = User.objects.create_user(username='doomed_avatar', password='StrongPassword!23', role=Role.EMPLOYEE)
            doomed.avatar.save(
                'solo.png', SimpleUploadedFile('solo.png', _make_image_bytes('PNG')), save=True,
            )
            solo_name = doomed.avatar.name
            storage = doomed.avatar.storage

            # Rollback keeps file.
            with self.captureOnCommitCallbacks(execute=True):
                with transaction.atomic():
                    self.client.post(reverse('identity:user_delete', kwargs={'pk': doomed.pk}))
                    transaction.set_rollback(True)
            self.assertTrue(storage.exists(solo_name))

            # Commit deletes file.
            with self.captureOnCommitCallbacks(execute=True):
                resp = self.client.post(reverse('identity:user_delete', kwargs={'pk': doomed.pk}))
                self.assertEqual(resp.status_code, 302)
                self.assertTrue(storage.exists(solo_name))
            self.assertFalse(storage.exists(solo_name))

            # Shared avatar kept until last referencing user is deleted.
            u1 = User.objects.create_user(username='shared_av_1', password='StrongPassword!23', role=Role.EMPLOYEE)
            u2 = User.objects.create_user(username='shared_av_2', password='StrongPassword!23', role=Role.EMPLOYEE)
            u1.avatar.save(
                'shared.png', SimpleUploadedFile('shared.png', _make_image_bytes('PNG')), save=True,
            )
            shared_name = u1.avatar.name
            User.objects.filter(pk=u2.pk).update(avatar=shared_name)

            with self.captureOnCommitCallbacks(execute=True):
                resp1 = self.client.post(reverse('identity:user_delete', kwargs={'pk': u1.pk}))
                self.assertEqual(resp1.status_code, 302)
            self.assertTrue(storage.exists(shared_name))

            with self.captureOnCommitCallbacks(execute=True):
                resp2 = self.client.post(reverse('identity:user_delete', kwargs={'pk': u2.pk}))
                self.assertEqual(resp2.status_code, 302)
            self.assertFalse(storage.exists(shared_name))

    def test_dynamic_pages_have_no_store_and_avatar_keeps_own_cache_control(self):
        self.client.logout()
        login_resp = self.client.get(reverse('identity:login'))
        self.assertEqual(login_resp.status_code, 200)
        self.assertIn('no-store', login_resp.headers.get('Cache-Control', ''))

        self.client.force_login(self.owner)
        profile_resp = self.client.get(reverse('identity:profile'))
        self.assertEqual(profile_resp.status_code, 200)
        self.assertIn('no-store', profile_resp.headers.get('Cache-Control', ''))

        home_resp = self.client.get(reverse('home'))
        self.assertEqual(home_resp.status_code, 200)
        self.assertIn('no-store', home_resp.headers.get('Cache-Control', ''))

        with tempfile.TemporaryDirectory() as media_root, override_settings(MEDIA_ROOT=media_root):
            self.owner.avatar.save(
                'cached.png', SimpleUploadedFile('cached.png', _make_image_bytes('PNG')), save=True,
            )
            avatar_resp = self.client.get(self.avatar_url)
            b''.join(avatar_resp.streaming_content)
            self.assertEqual(avatar_resp.status_code, 200)
            self.assertEqual(avatar_resp.headers.get('Cache-Control'), 'private, max-age=300')

    def test_never_cache_middleware_sits_after_whitenoise_and_never_reads_request_user(self):
        mw = settings.MIDDLEWARE
        wn_idx = mw.index('whitenoise.middleware.WhiteNoiseMiddleware')
        self.assertEqual(mw[wn_idx + 1], 'config.middleware.NeverCacheMiddleware')

        class UserAccessForbiddenRequest:
            @property
            def user(self):
                raise AssertionError('NeverCacheMiddleware must not access request.user')

        req = UserAccessForbiddenRequest()
        dynamic_mw = NeverCacheMiddleware(lambda _r: HttpResponse('ok'))
        dynamic_resp = dynamic_mw(req)
        self.assertIn('no-store', dynamic_resp.headers.get('Cache-Control', ''))

        custom_mw = NeverCacheMiddleware(
            lambda _r: HttpResponse('img', headers={'Cache-Control': 'private, max-age=300'}),
        )
        custom_resp = custom_mw(req)
        self.assertEqual(custom_resp.headers.get('Cache-Control'), 'private, max-age=300')
        self.assertFalse(custom_resp.has_header('Expires'))
