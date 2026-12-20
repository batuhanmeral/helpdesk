from unittest.mock import patch

from django.conf import settings
from django.contrib.messages import get_messages
from django.contrib.messages.storage.fallback import FallbackStorage
from django.contrib.sessions.middleware import SessionMiddleware
from django.core.management import call_command
from django.core.management.base import CommandError
from django.db import DatabaseError
from django.test import RequestFactory, TestCase, override_settings
from django.urls import reverse

from identity.audit import _client_ip
from identity.models import Role, User
from identity.views import user_bulk_action_view, user_deactivate_view, user_delete_view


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

    @override_settings(TRUSTED_PROXIES={'10.0.0.1'})
    def test_client_ip_rejects_zone_ids_and_normalizes_mapped_ipv4(self):
        request = RequestFactory().get('/', REMOTE_ADDR='10.0.0.1')
        request.META['HTTP_X_FORWARDED_FOR'] = '2001:db8::1%eth0'
        self.assertIsNone(_client_ip(request))
        request.META['HTTP_X_FORWARDED_FOR'] = '::ffff:192.0.2.1'
        self.assertEqual(_client_ip(request), '192.0.2.1')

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
        resp = self.client.post(reverse('identity:profile_delete'), {'password': 'StrongPassword!23'})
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
        resp = self.client.post(reverse('identity:profile_delete'), {'password': 'StrongPassword!23'})
        self.assertEqual(resp.status_code, 302)
        second_admin.refresh_from_db()
        self.assertFalse(second_admin.is_active)

        self.client.force_login(self.admin)
        resp2 = self.client.post(reverse('identity:profile_delete'), {'password': 'StrongPassword!23'})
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
        # Keep an authenticated stale second_admin object while deactivating it in DB
        # so the view runs (rather than login_required redirecting to login).
        User.objects.filter(pk=second_admin.pk).update(is_active=False)

        factory = RequestFactory()

        def make_post(path, data=None):
            req = factory.post(path, data or {})
            req.user = second_admin
            SessionMiddleware(lambda r: None).process_request(req)
            req.session.save()
            req._messages = FallbackStorage(req)
            return req

        req_del = make_post(reverse('identity:user_delete', kwargs={'pk': self.admin.pk}))
        resp_del = user_delete_view(req_del, pk=self.admin.pk)
        self.assertEqual(resp_del.status_code, 302)
        self.assertEqual(resp_del['Location'], reverse('identity:user_detail', kwargs={'pk': self.admin.pk}))
        self.assertIn(
            'Sistemdeki son aktif admin hesabı silinemez.',
            [m.message for m in get_messages(req_del)],
        )
        self.assertTrue(User.objects.filter(pk=self.admin.pk).exists())

        req_deact = make_post(reverse('identity:user_deactivate', kwargs={'pk': self.admin.pk}))
        resp_deact = user_deactivate_view(req_deact, pk=self.admin.pk)
        self.assertEqual(resp_deact.status_code, 302)
        self.assertEqual(resp_deact['Location'], reverse('identity:user_detail', kwargs={'pk': self.admin.pk}))
        self.assertIn(
            'Sistemdeki son aktif admin hesabı deaktif edilemez.',
            [m.message for m in get_messages(req_deact)],
        )
        self.admin.refresh_from_db()
        self.assertTrue(self.admin.is_active)

        req_bulk = make_post(reverse('identity:user_bulk_action'), {
            'action': 'deactivate',
            'user_ids': [str(self.admin.pk)],
        })
        resp_bulk = user_bulk_action_view(req_bulk)
        self.assertEqual(resp_bulk.status_code, 302)
        self.assertEqual(resp_bulk['Location'], reverse('identity:user_list'))
        self.assertIn(
            'Sistemdeki son aktif admin hesabı deaktif edilemez.',
            [m.message for m in get_messages(req_bulk)],
        )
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
        for bad_dept in ('abc', '²', '999999999999999999999999999', '-5', '9' * 5000):
            resp = self.client.get(f'{list_url}?department={bad_dept}')
            self.assertEqual(resp.status_code, 200)

    # H14: seed_demo refuses to run when DEBUG is False
    @override_settings(DEBUG=False)
    def test_seed_demo_refuses_when_debug_is_false(self):
        with self.assertRaises(CommandError):
            call_command('seed_demo')
        self.assertFalse(User.objects.filter(username='admin').exists())
