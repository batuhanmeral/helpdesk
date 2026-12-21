from django.test import Client, TestCase
from django.urls import reverse

from departments.models import Department
from identity.models import Role, User


class SessionRevocationTests(TestCase):
    def setUp(self):
        self.admin = User.objects.create_user(username='operator', role=Role.ADMIN)
        self.user = User.objects.create_user(username='member')
        self.client.force_login(self.admin)
        self.browser = Client()
        self.browser.force_login(self.user)

    def assert_revoked(self):
        self.user.refresh_from_db()
        self.assertTrue(self.user.is_active)
        profile = reverse('identity:profile')
        self.assertRedirects(self.browser.get(profile), f"{reverse('identity:login')}?next={profile}",
                             fetch_redirect_response=False)
        self.browser.force_login(self.user)
        self.assertEqual(self.browser.get(profile).status_code, 200)

    def test_reactivation_does_not_restore_old_session(self):
        url = reverse('identity:user_deactivate', args=[self.user.pk])
        self.client.post(url)
        self.user.refresh_from_db()
        self.assertFalse(self.user.is_active)
        self.client.post(url)
        self.assert_revoked()

    def test_bulk_deactivation_revokes_old_session(self):
        url = reverse('identity:user_bulk_action')
        self.client.post(url, {'action': 'deactivate', 'user_ids': [self.user.pk]})
        self.user.refresh_from_db()
        self.assertFalse(self.user.is_active)
        self.client.post(reverse('identity:user_deactivate', args=[self.user.pk]))
        self.assert_revoked()

    def test_promotion_requires_fresh_login(self):
        self.user.role = Role.ADMIN
        self.user.save(update_fields=['role'])
        self.assert_revoked()

    def test_department_transfer_requires_fresh_login(self):
        self.user.department = Department.objects.create(name='Support')
        self.user.save(update_fields=['department'])
        self.assert_revoked()

    def test_stale_save_cannot_restore_revoked_session(self):
        current = User.objects.get(pk=self.user.pk)
        for active in (False, True):
            current.is_active = active
            current.save(update_fields=['is_active'])
        self.user.save()
        self.assert_revoked()

    def test_unchanged_access_keeps_session(self):
        self.user.first_name = 'Updated'
        self.user.save(update_fields=['first_name', 'role', 'department', 'is_active'])
        self.assertEqual(self.browser.get(reverse('identity:profile')).status_code, 200)
