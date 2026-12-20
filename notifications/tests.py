from django.test import TestCase
from django.urls import reverse

from identity.models import Role, User
from notifications.models import Notification


class NotificationReadCsrfTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.owner = User.objects.create_user(
            username='notif_owner',
            password='StrongPassword!23',
            role=Role.EMPLOYEE,
        )
        cls.other = User.objects.create_user(
            username='notif_other',
            password='StrongPassword!23',
            role=Role.EMPLOYEE,
        )
        cls.notification = Notification.objects.create(
            recipient=cls.owner,
            message='Yeni bilet atandi.',
            is_read=False,
        )

    # G2: GET on notification detail must not change is_read
    def test_notification_detail_get_does_not_mark_as_read(self):
        self.client.force_login(self.owner)
        url = reverse('notifications:notification_detail', kwargs={'pk': self.notification.pk})

        resp = self.client.get(url)
        self.assertEqual(resp.status_code, 200)
        self.notification.refresh_from_db()
        self.assertFalse(self.notification.is_read)

        # Detail page shows POST button to mark as read while unread.
        mark_url = reverse('notifications:notification_mark_read', kwargs={'pk': self.notification.pk})
        self.assertContains(resp, f'action="{mark_url}"')

    # H11 (notifications part): mark_read is POST-only
    def test_notification_mark_read_rejects_get(self):
        self.client.force_login(self.owner)
        url = reverse('notifications:notification_mark_read', kwargs={'pk': self.notification.pk})

        resp = self.client.get(url)
        self.assertEqual(resp.status_code, 405)
        self.notification.refresh_from_db()
        self.assertFalse(self.notification.is_read)

    def test_notification_mark_read_post_marks_read_and_redirects_to_list(self):
        self.client.force_login(self.owner)
        url = reverse('notifications:notification_mark_read', kwargs={'pk': self.notification.pk})

        resp = self.client.post(url)
        self.assertEqual(resp.status_code, 302)
        self.assertEqual(resp['Location'], reverse('notifications:notification_list'))
        self.notification.refresh_from_db()
        self.assertTrue(self.notification.is_read)

    def test_notification_one_click_open_post_marks_read_and_redirects_to_detail(self):
        self.client.force_login(self.owner)
        mark_url = reverse('notifications:notification_mark_read', kwargs={'pk': self.notification.pk})
        detail_url = reverse('notifications:notification_detail', kwargs={'pk': self.notification.pk})

        resp = self.client.post(mark_url, {'open': '1'})
        self.assertEqual(resp.status_code, 302)
        self.assertEqual(resp['Location'], detail_url)
        self.notification.refresh_from_db()
        self.assertTrue(self.notification.is_read)

    def test_notification_detail_mark_read_button_redirects_back_to_detail(self):
        self.client.force_login(self.owner)
        mark_url = reverse('notifications:notification_mark_read', kwargs={'pk': self.notification.pk})
        detail_url = reverse('notifications:notification_detail', kwargs={'pk': self.notification.pk})

        resp = self.client.post(mark_url, {'next': 'detail'})
        self.assertEqual(resp.status_code, 302)
        self.assertEqual(resp['Location'], detail_url)
        self.notification.refresh_from_db()
        self.assertTrue(self.notification.is_read)

    def test_notification_mark_read_denied_for_other_user(self):
        self.client.force_login(self.other)
        url = reverse('notifications:notification_mark_read', kwargs={'pk': self.notification.pk})

        resp = self.client.post(url)
        self.assertEqual(resp.status_code, 403)
        self.notification.refresh_from_db()
        self.assertFalse(self.notification.is_read)

    def test_notification_list_uses_post_forms_for_unread_items(self):
        self.client.force_login(self.owner)
        resp = self.client.get(reverse('notifications:notification_list'))
        self.assertEqual(resp.status_code, 200)
        mark_url = reverse('notifications:notification_mark_read', kwargs={'pk': self.notification.pk})
        html = resp.content.decode()
        self.assertIn(f'action="{mark_url}"', html)
        self.assertIn('name="open" value="1"', html)
        self.assertNotIn(f'href="{mark_url}"', html)
