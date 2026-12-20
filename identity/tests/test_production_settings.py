import json
import os
import re
import subprocess
import sys
import tempfile
from pathlib import Path

from django.conf import settings
from django.core.management import call_command
from django.http import HttpResponseNotFound
from django.test import RequestFactory, TestCase, override_settings


class ProductionDefaultsStaticAndSriTests(TestCase):
    # H8: DEBUG defaults to False and enables HTTPS/cookie security when unset
    def test_debug_defaults_to_false_and_enables_production_security_when_unset(self):
        env = os.environ.copy()
        env.pop('DEBUG', None)
        env.pop('SECURE_SSL_REDIRECT', None)
        env.pop('SECURE_HSTS_SECONDS', None)
        env.pop('SECURE_HSTS_INCLUDE_SUBDOMAINS', None)
        env.pop('SECURE_HSTS_PRELOAD', None)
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
        data = json.loads(result.stdout.strip())
        self.assertIs(data['DEBUG'], False)
        self.assertIs(data['SECURE_SSL_REDIRECT'], True)
        self.assertIs(data['SESSION_COOKIE_SECURE'], True)
        self.assertIs(data['CSRF_COOKIE_SECURE'], True)
        self.assertEqual(data['SECURE_HSTS_SECONDS'], 3600)
        self.assertIs(data['SECURE_HSTS_INCLUDE_SUBDOMAINS'], False)
        self.assertIs(data['SECURE_HSTS_PRELOAD'], False)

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
