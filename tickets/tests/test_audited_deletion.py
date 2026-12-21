from unittest.mock import patch

from django.db import DatabaseError
from django.test import TestCase
from django.urls import reverse

from departments.models import Category, Department
from identity.models import AuditLog, Role, User
from tickets.models import CannedResponse, Tag


class AuditedDeletionTests(TestCase):
    def setUp(self):
        self.client.force_login(User.objects.create_user(username='operator', role=Role.ADMIN))

    def test_only_post_can_delete_and_writes_an_audit_entry(self):
        department = Department.objects.create(name='Support')
        for route, obj in (
            ('tickets:tag_delete', Tag.objects.create(name='urgent')),
            ('tickets:canned_response_delete', CannedResponse.objects.create(title='reply', body='ok')),
            ('departments:category_delete', Category.objects.create(name='Access', department=department)),
            ('departments:department_delete', department),
        ):
            with self.subTest(route=route):
                url = reverse(route, args=[obj.pk])
                records = type(obj).objects.filter(pk=obj.pk)
                self.assertEqual(self.client.delete(url).status_code, 405)
                self.assertTrue(records.exists())
                before = AuditLog.objects.count()
                self.assertEqual(self.client.post(url).status_code, 302)
                self.assertFalse(records.exists())
                self.assertEqual(AuditLog.objects.count(), before + 1)

    def test_failed_audit_rolls_back_deletion(self):
        tag = Tag.objects.create(name='urgent')
        with patch('tickets.views.audit_log', side_effect=DatabaseError), self.assertRaises(DatabaseError):
            self.client.post(reverse('tickets:tag_delete', args=[tag.pk]))
        self.assertTrue(Tag.objects.filter(pk=tag.pk).exists())
