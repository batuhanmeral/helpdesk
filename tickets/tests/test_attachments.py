from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase, override_settings
from django.urls import reverse

from identity.models import Role
from tickets.models import TicketAttachment, TicketComment

from .factories import TicketFactoryMixin


@override_settings(STORAGES={
    'default': {'BACKEND': 'django.core.files.storage.InMemoryStorage'},
    'staticfiles': {'BACKEND': 'django.contrib.staticfiles.storage.StaticFilesStorage'},
})
class TicketAttachmentDownloadTests(TicketFactoryMixin, TestCase):

    @classmethod
    def setUpTestData(cls):
        cls.dept = cls.create_department()
        cls.other_dept = cls.create_department('HR')
        cls.requester = cls.create_user('requester', Role.EMPLOYEE)
        cls.other_employee = cls.create_user('other_emp', Role.EMPLOYEE)
        cls.dept_agent = cls.create_user('dept_agent', Role.AGENT, cls.dept)
        cls.dept_manager = cls.create_user('dept_manager', Role.MANAGER, cls.dept)
        cls.foreign_agent = cls.create_user('foreign_agent', Role.AGENT, cls.other_dept)
        cls.deptless_agent = cls.create_user('deptless_agent', Role.AGENT)
        cls.admin = cls.create_user('admin_dl', Role.ADMIN)

    def make_pdf(self, name='report.pdf', content=b'%PDF-1.7 test'):
        return SimpleUploadedFile(name, content)

    def assert_download_ok(self, response, expected_bytes, expected_filename):
        self.assertEqual(response.status_code, 200)
        self.assertEqual(b''.join(response.streaming_content), expected_bytes)
        self.assertEqual(response.headers['X-Content-Type-Options'], 'nosniff')
        disposition = response.headers['Content-Disposition']
        self.assertTrue(disposition.startswith('attachment;'))
        self.assertIn(expected_filename, disposition)

    def test_ticket_and_public_comment_attachment_access_by_role(self):
        ticket = self.create_ticket(self.requester, self.dept)
        att = TicketAttachment.objects.create(
            ticket=ticket, uploaded_by=self.requester,
            file=self.make_pdf('invoice.pdf', b'%PDF-1.7 invoice'),
        )
        comment = TicketComment.objects.create(
            ticket=ticket, author=self.dept_agent, content='See file',
            attachment=self.make_pdf('reply.pdf', b'%PDF-1.7 reply'),
        )
        targets = [
            (
                reverse('tickets:ticket_attachment_download', args=[att.pk]),
                b'%PDF-1.7 invoice',
                att.filename,
                TicketAttachment,
                att.pk,
            ),
            (
                reverse('tickets:comment_attachment_download', args=[comment.pk]),
                b'%PDF-1.7 reply',
                comment.filename,
                TicketComment,
                comment.pk,
            ),
        ]

        for url, payload, filename, model, pk in targets:
            # Anonymous gets login redirect.
            self.client.logout()
            anon_resp = self.client.get(url)
            self.assertEqual(anon_resp.status_code, 302)
            self.assertIn(reverse('identity:login'), anon_resp['Location'])

            for user in (self.requester, self.dept_agent, self.dept_manager, self.admin):
                with self.subTest(url=url, allowed=user.username):
                    self.client.force_login(user)
                    self.assert_download_ok(self.client.get(url), payload, filename)

            before = model.objects.filter(pk=pk).values().get()
            for user in (self.foreign_agent, self.deptless_agent, self.other_employee):
                with self.subTest(url=url, denied=user.username):
                    self.client.force_login(user)
                    resp = self.client.get(url)
                    self.assertEqual(resp.status_code, 404)
                    self.assertEqual(model.objects.filter(pk=pk).values().get(), before)

    def test_departmentless_agent_denied_on_departmentless_ticket(self):
        ticket = self.create_ticket(self.requester, department=None)
        att = TicketAttachment.objects.create(
            ticket=ticket, uploaded_by=self.requester, file=self.make_pdf('nod.pdf'),
        )
        comment = TicketComment.objects.create(
            ticket=ticket, author=self.requester, content='Note',
            attachment=self.make_pdf('nod_c.pdf'),
        )
        self.client.force_login(self.deptless_agent)
        att_before = TicketAttachment.objects.filter(pk=att.pk).values().get()
        comment_before = TicketComment.objects.filter(pk=comment.pk).values().get()

        self.assertEqual(
            self.client.get(reverse('tickets:ticket_attachment_download', args=[att.pk])).status_code,
            404,
        )
        self.assertEqual(
            self.client.get(reverse('tickets:comment_attachment_download', args=[comment.pk])).status_code,
            404,
        )
        self.assertEqual(TicketAttachment.objects.filter(pk=att.pk).values().get(), att_before)
        self.assertEqual(TicketComment.objects.filter(pk=comment.pk).values().get(), comment_before)

    def test_internal_note_attachment_access(self):
        ticket = self.create_ticket(self.requester, self.dept)
        internal_comment = TicketComment.objects.create(
            ticket=ticket, author=self.dept_agent, content='Secret',
            is_internal=True,
            attachment=self.make_pdf('secret.pdf', b'%PDF-1.7 secret'),
        )
        url = reverse('tickets:comment_attachment_download', args=[internal_comment.pk])
        before = TicketComment.objects.filter(pk=internal_comment.pk).values().get()

        for user in (self.dept_agent, self.dept_manager, self.admin):
            with self.subTest(allowed=user.username):
                self.client.force_login(user)
                self.assert_download_ok(
                    self.client.get(url), b'%PDF-1.7 secret', internal_comment.filename,
                )

        for user in (self.requester, self.foreign_agent, self.deptless_agent, self.other_employee):
            with self.subTest(denied=user.username):
                self.client.force_login(user)
                resp = self.client.get(url)
                self.assertEqual(resp.status_code, 404)
                self.assertEqual(TicketComment.objects.filter(pk=internal_comment.pk).values().get(), before)

    def test_admin_requester_cannot_download_internal_note_attachment(self):
        ticket = self.create_ticket(self.admin, self.dept)
        internal_comment = TicketComment.objects.create(
            ticket=ticket, author=self.dept_agent, content='Internal for admin ticket',
            is_internal=True,
            attachment=self.make_pdf('admin_secret.pdf', b'%PDF-1.7 hidden'),
        )
        url = reverse('tickets:comment_attachment_download', args=[internal_comment.pk])
        before = TicketComment.objects.filter(pk=internal_comment.pk).values().get()

        self.client.force_login(self.admin)
        self.assertEqual(self.client.get(url).status_code, 404)
        self.assertEqual(TicketComment.objects.filter(pk=internal_comment.pk).values().get(), before)

        self.client.force_login(self.dept_agent)
        self.assert_download_ok(
            self.client.get(url), b'%PDF-1.7 hidden', internal_comment.filename,
        )

    def test_missing_file_on_storage_and_empty_comment_attachment_return_404(self):
        ticket = self.create_ticket(self.requester, self.dept)
        att = TicketAttachment.objects.create(
            ticket=ticket, uploaded_by=self.requester, file=self.make_pdf('gone.pdf'),
        )
        comment = TicketComment.objects.create(
            ticket=ticket, author=self.requester, content='Has file',
            attachment=self.make_pdf('gone_c.pdf'),
        )
        plain_comment = TicketComment.objects.create(
            ticket=ticket, author=self.requester, content='No file',
        )

        att.file.storage.delete(att.file.name)
        comment.attachment.storage.delete(comment.attachment.name)

        self.client.force_login(self.requester)
        for url in (
            reverse('tickets:ticket_attachment_download', args=[att.pk]),
            reverse('tickets:comment_attachment_download', args=[comment.pk]),
            reverse('tickets:comment_attachment_download', args=[plain_comment.pk]),
        ):
            with self.subTest(url=url):
                self.assertEqual(self.client.get(url).status_code, 404)

    def test_download_views_reject_post(self):
        ticket = self.create_ticket(self.requester, self.dept)
        att = TicketAttachment.objects.create(
            ticket=ticket, uploaded_by=self.requester, file=self.make_pdf('a.pdf'),
        )
        comment = TicketComment.objects.create(
            ticket=ticket, author=self.requester, attachment=self.make_pdf('c.pdf'),
        )
        self.client.force_login(self.requester)
        self.assertEqual(
            self.client.post(reverse('tickets:ticket_attachment_download', args=[att.pk])).status_code,
            405,
        )
        self.assertEqual(
            self.client.post(reverse('tickets:comment_attachment_download', args=[comment.pk])).status_code,
            405,
        )

    def test_detail_and_edit_pages_contain_no_media_links(self):
        ticket = self.create_ticket(self.requester, self.dept)
        att = TicketAttachment.objects.create(
            ticket=ticket, uploaded_by=self.requester, file=self.make_pdf('doc.pdf'),
        )
        public_comment = TicketComment.objects.create(
            ticket=ticket, author=self.dept_agent, content='Public',
            attachment=self.make_pdf('pub.pdf'),
        )
        internal_comment = TicketComment.objects.create(
            ticket=ticket, author=self.dept_agent, content='Internal',
            is_internal=True,
            attachment=self.make_pdf('priv.pdf'),
        )
        att_url = reverse('tickets:ticket_attachment_download', args=[att.pk])
        pub_url = reverse('tickets:comment_attachment_download', args=[public_comment.pk])
        priv_url = reverse('tickets:comment_attachment_download', args=[internal_comment.pk])

        for user, sees_internal in ((self.requester, False), (self.dept_agent, True)):
            with self.subTest(user=user.username):
                self.client.force_login(user)
                resp = self.client.get(reverse('tickets:ticket_detail', args=[ticket.pk]))
                self.assertEqual(resp.status_code, 200)
                self.assertContains(resp, att_url)
                self.assertContains(resp, pub_url)
                if sees_internal:
                    self.assertContains(resp, priv_url)
                else:
                    self.assertNotContains(resp, priv_url)
                self.assertNotContains(resp, '/media/')

        self.client.force_login(self.requester)
        edit_resp = self.client.get(reverse('tickets:ticket_update', args=[ticket.pk]))
        self.assertEqual(edit_resp.status_code, 200)
        self.assertContains(edit_resp, att_url)
        self.assertNotContains(edit_resp, '/media/')
