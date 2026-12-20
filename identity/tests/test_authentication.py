import io
import json
import logging
import os
import subprocess
import sys
import tempfile
from pathlib import Path
from unittest.mock import patch

from django.conf import settings
from django.contrib.messages import get_messages
from django.core.handlers.exception import convert_exception_to_response
from django.test import RequestFactory, TestCase, override_settings
from django.urls import reverse
from django.utils.log import configure_logging

from identity.models import AuditLog, Role, User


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


class SessionLoggingHstsAndAxesTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.user = User.objects.create_user(
            username='axes_proxy_user',
            password='StrongPassword!23',
            role=Role.EMPLOYEE,
            is_active=True,
        )
        cls.login_url = reverse('identity:login')

    def test_axes_lockout_uses_client_ip_callable_with_trusted_proxies(self):
        self.assertEqual(settings.AXES_CLIENT_IP_CALLABLE, 'identity.audit._client_ip')
        with override_settings(TRUSTED_PROXIES={'10.0.0.1'}):
            for _ in range(5):
                self.client.post(
                    self.login_url,
                    {'username': 'axes_proxy_user', 'password': 'WrongPassword!11'},
                    REMOTE_ADDR='10.0.0.1',
                    HTTP_X_FORWARDED_FOR='203.0.113.10',
                )
            locked_resp = self.client.post(
                self.login_url,
                {'username': 'axes_proxy_user', 'password': 'StrongPassword!23'},
                REMOTE_ADDR='10.0.0.1',
                HTTP_X_FORWARDED_FOR='203.0.113.10',
            )
            self.assertNotIn('_auth_user_id', self.client.session)
            self.assertNotEqual(locked_resp.status_code, 302)

            other_ip_resp = self.client.post(
                self.login_url,
                {'username': 'axes_proxy_user', 'password': 'StrongPassword!23'},
                REMOTE_ADDR='10.0.0.1',
                HTTP_X_FORWARDED_FOR='203.0.113.20',
            )
            self.assertEqual(other_ip_resp.status_code, 302)
            self.assertEqual(other_ip_resp['Location'], reverse('home'))
            self.assertIn('_auth_user_id', self.client.session)

    def test_axes_ignores_forged_headers_and_locks_unknown_addresses(self):
        for proxies, remote, prefix in [
            (set(), '192.0.2.10', '203.0.113.'),
            ({'10.0.0.1'}, '10.0.0.1', 'invalid-'),
        ]:
            with self.subTest(proxies=proxies), override_settings(TRUSTED_PROXIES=proxies):
                for index in range(6):
                    password = 'StrongPassword!23' if index == 5 else 'WrongPassword!11'
                    response = self.client.post(
                        self.login_url, {'username': self.user.username, 'password': password},
                        REMOTE_ADDR=remote, HTTP_X_FORWARDED_FOR=f'{prefix}{index}',
                    )
                    self.assertEqual(response.status_code, 429 if index >= 4 else 200)
                self.assertNotIn('_auth_user_id', self.client.session)

    def test_failed_login_does_not_log_client_headers_or_credentials(self):
        with self.assertLogs('axes', level='WARNING') as logs:
            self.client.post(
                self.login_url, {'username': self.user.username, 'password': 'WrongPassword!11'},
                HTTP_USER_AGENT='private-browser-marker', REMOTE_ADDR='192.0.2.99',
            )
        for value in (self.user.username, 'WrongPassword!11', 'private-browser-marker', '192.0.2.99'):
            self.assertNotIn(value, ''.join(logs.output))

    def test_session_cookie_age_is_twelve_hours(self):
        self.assertEqual(settings.SESSION_COOKIE_AGE, 12 * 60 * 60)
        self.client.force_login(self.user)
        self.assertEqual(self.client.session.get_expiry_age(), 12 * 60 * 60)

    def test_logging_writes_request_exceptions_to_stderr_when_debug_false_without_duplicates(self):
        self.assertIs(settings.LOGGING.get('disable_existing_loggers'), False)
        configure_logging(settings.LOGGING_CONFIG, settings.LOGGING)

        django_logger = logging.getLogger('django')
        server_logger = logging.getLogger('django.server')
        self.assertTrue(django_logger.handlers)
        handler = django_logger.handlers[0]
        self.assertIsInstance(handler, logging.StreamHandler)
        self.assertIs(handler.stream, sys.stderr)

        def boom_view(_request):
            raise RuntimeError('unhandled boom 500')

        wrapped = convert_exception_to_response(boom_view)
        req = RequestFactory().post('/boom/?token=query-marker', {'password': 'form-marker'},
                                    HTTP_COOKIE='sessionid=cookie-marker')

        buf_false = io.StringIO()
        with override_settings(DEBUG=False), patch.object(handler, 'stream', buf_false):
            resp = wrapped(req)
        self.assertEqual(resp.status_code, 500)
        out_false = buf_false.getvalue()
        self.assertIn('Traceback', out_false)
        self.assertEqual(out_false.count('RuntimeError: unhandled boom 500'), 1)
        for value in ('form-marker', 'cookie-marker', 'query-marker'):
            self.assertNotIn(value, out_false)

        buf_true = io.StringIO()
        with override_settings(DEBUG=True), patch.object(handler, 'stream', buf_true):
            logging.getLogger('django.request').error('Duplicate check line')
        self.assertEqual(buf_true.getvalue().count('Duplicate check line'), 1)

        self.assertFalse(server_logger.disabled)
        self.assertFalse(server_logger.propagate)
        self.assertTrue(server_logger.handlers)
        server_handler = server_logger.handlers[0]
        server_buf = io.StringIO()
        with patch.object(server_handler, 'stream', server_buf):
            server_logger.info('"GET / HTTP/1.1" 200 123')
        self.assertEqual(server_buf.getvalue().count('"GET / HTTP/1.1" 200 123'), 1)

    def test_hsts_env_vars_silenced_checks_deploy_check_and_env_example(self):
        self.assertEqual(settings.SILENCED_SYSTEM_CHECKS, ['security.W005', 'security.W021'])

        env = os.environ.copy()
        env['DEBUG'] = 'False'
        env['ALLOWED_HOSTS'] = 'example.invalid'
        env['SECRET_KEY'] = 'aB3!xZ9@mN7#qW5$pL1%kR8^vT2&yU4*jH6(fG0)dS3+cV9=bN1'
        env['DB_ENGINE'] = 'django.db.backends.sqlite3'
        env['DB_NAME'] = ':memory:'
        env['SECURE_HSTS_SECONDS'] = '86400'
        env['SECURE_HSTS_INCLUDE_SUBDOMAINS'] = 'True'
        env['SECURE_HSTS_PRELOAD'] = 'True'
        pythonpath_entries = [str(settings.BASE_DIR)] + [p for p in sys.path if p]
        env['PYTHONPATH'] = os.pathsep.join(pythonpath_entries)

        code = (
            'import json, config.settings as s; '
            'print(json.dumps({'
            '"seconds": s.SECURE_HSTS_SECONDS, '
            '"subdomains": s.SECURE_HSTS_INCLUDE_SUBDOMAINS, '
            '"preload": s.SECURE_HSTS_PRELOAD'
            '}))'
        )
        with tempfile.TemporaryDirectory() as empty_cwd:
            res = subprocess.run(
                [sys.executable, '-c', code],
                cwd=empty_cwd,
                env=env,
                capture_output=True,
                text=True,
                check=True,
            )
            data = json.loads(res.stdout.strip())
            self.assertEqual(data, {'seconds': 86400, 'subdomains': True, 'preload': True})

            env.pop('SECURE_HSTS_SECONDS', None)
            env.pop('SECURE_HSTS_INCLUDE_SUBDOMAINS', None)
            env.pop('SECURE_HSTS_PRELOAD', None)
            check_res = subprocess.run(
                [
                    sys.executable,
                    str(Path(settings.BASE_DIR) / 'manage.py'),
                    'check',
                    '--deploy',
                    '--fail-level',
                    'WARNING',
                ],
                cwd=empty_cwd,
                env=env,
                capture_output=True,
                text=True,
            )
            self.assertEqual(check_res.returncode, 0, check_res.stderr + check_res.stdout)

        env_example = (Path(settings.BASE_DIR) / '.env.example').read_text(encoding='utf-8')
        self.assertIn('\nDEBUG=False\n', env_example)
        self.assertNotIn('\nDEBUG=True\n', env_example)
        self.assertIn('SECURE_HSTS_SECONDS', env_example)
        self.assertIn('SECURE_HSTS_INCLUDE_SUBDOMAINS', env_example)
        self.assertIn('SECURE_HSTS_PRELOAD', env_example)
