import importlib
import re
from unittest.mock import patch

from django.contrib.messages import get_messages
from django.db import DatabaseError, connection
from django.test import TestCase
from django.urls import reverse
from django.utils import translation

from identity.models import AuditLog, Role, User
from identity.password_attempts import PROFILE_DELETE_FAILED_ACTION
from identity.views import UserCreateForm, UserUpdateForm


class AdminPasswordResetFormsAuditAndStaffTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.admin = User.objects.create_user(
            username='pw_admin',
            password='StrongPassword!23',
            role=Role.ADMIN,
            is_active=True,
        )
        cls.manager = User.objects.create_user(
            username='pw_manager',
            password='StrongPassword!23',
            role=Role.MANAGER,
            is_active=True,
        )
        cls.employee = User.objects.create_user(
            username='pw_employee',
            password='OldValidPassword!11',
            first_name='Zeynep',
            last_name='Arslan',
            email='zeynep@example.com',
            role=Role.EMPLOYEE,
            is_active=True,
        )

    def test_reset_rechecks_admin_and_validates_against_locked_target(self):
        self.client.force_login(self.admin)
        url = reverse('identity:user_password_reset', args=[self.employee.pk])
        data = {'new_password1': 'NewTargetName', 'new_password2': 'NewTargetName'}
        original = User.objects.select_for_update

        def rename(*args, **kwargs):
            User.objects.filter(pk=self.employee.pk).update(username='NewTargetName')
            return original(*args, **kwargs)

        with patch.object(User.objects, 'select_for_update', side_effect=rename):
            response = self.client.post(url, data)
        self.assertEqual(response.status_code, 200)
        self.assertIn('new_password2', response.context['form'].errors)

        def demote(*args, **kwargs):
            User.objects.filter(pk=self.admin.pk).update(role=Role.EMPLOYEE)
            return original(*args, **kwargs)

        with patch.object(User.objects, 'select_for_update', side_effect=demote):
            response = self.client.post(url, dict.fromkeys(data, 'DifferentValid!348'))
        self.assertEqual(response.status_code, 403)
        self.employee.refresh_from_db()
        self.assertTrue(self.employee.check_password('OldValidPassword!11'))
        self.assertFalse(AuditLog.objects.exists())

    def test_stale_admin_form_cannot_reactivate_or_restore_a_role(self):
        self.client.force_login(self.admin)
        url = reverse('identity:user_update', args=[self.manager.pk])
        page = self.client.get(url)
        data = {'username': self.manager.username, 'role': Role.MANAGER, 'is_active': 'on'}
        data.update(re.findall(r'type="hidden" name="(original_\w+)" value="([^"]*)"', page.content.decode()))
        User.objects.filter(pk=self.manager.pk).update(role=Role.EMPLOYEE, is_active=False)
        response = self.client.post(url, data)
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.context['form'].errors)
        data.update(re.findall(r'type="hidden" name="(original_\w+)" value="([^"]*)"', response.content.decode()))
        self.assertEqual(self.client.post(url, data).status_code, 200)
        self.manager.refresh_from_db()
        self.assertFalse(self.manager.is_active)
        self.assertEqual(self.manager.role, Role.EMPLOYEE)
        self.assertFalse(AuditLog.objects.exists())

    def test_single_user_actions_recheck_the_locked_admin(self):
        self.client.force_login(self.admin)
        original = User.objects.select_for_update

        def demote(*args, **kwargs):
            User.objects.filter(pk=self.admin.pk).update(role=Role.EMPLOYEE)
            return original(*args, **kwargs)

        for action in ('approve', 'deactivate', 'update', 'create', 'delete'):
            with self.subTest(action=action):
                User.objects.filter(pk=self.admin.pk).update(role=Role.ADMIN)
                User.objects.filter(pk=self.employee.pk).update(is_active=action != 'approve')
                args = [] if action == 'create' else [self.employee.pk]
                url = reverse(f'identity:user_{action}', args=args)
                data = {'username': 'fresh_user', 'role': Role.EMPLOYEE, 'password': 'DifferentValid!348'}
                with patch.object(User.objects, 'select_for_update', side_effect=demote):
                    response = self.client.post(url, data)
                self.assertEqual(response.status_code, 403)
                self.employee.refresh_from_db()
                self.assertEqual(self.employee.is_active, action != 'approve')
                self.assertFalse(User.objects.filter(username='fresh_user').exists())
                self.assertFalse(AuditLog.objects.exists())

    def test_bulk_actions_recheck_the_locked_admin(self):
        self.client.force_login(self.admin)
        url = reverse('identity:user_bulk_action')
        original = User.objects.select_for_update

        def demote(*args, **kwargs):
            User.objects.filter(pk=self.admin.pk).update(role=Role.EMPLOYEE)
            return original(*args, **kwargs)

        for action, active in [('approve', False), ('deactivate', True)]:
            with self.subTest(action=action):
                User.objects.filter(pk=self.admin.pk).update(role=Role.ADMIN)
                User.objects.filter(pk=self.employee.pk).update(is_active=active)
                with patch.object(User.objects, 'select_for_update', side_effect=demote):
                    response = self.client.post(url, {'action': action, 'user_ids': [self.employee.pk]})
                self.assertEqual(response.status_code, 403)
                self.employee.refresh_from_db()
                self.assertEqual(self.employee.is_active, active)
                self.assertFalse(AuditLog.objects.exists())

    def test_username_lock_precedes_ordered_admin_and_target_locks(self):
        from django.test.utils import CaptureQueriesContext

        self.client.force_login(self.admin)
        url = reverse('identity:user_update', args=[self.employee.pk])
        lock_positions = []
        with CaptureQueriesContext(connection) as queries, patch('identity.locking.lock_identity_key') as lock:
            lock.side_effect = lambda *args: lock_positions.append(len(queries))
            response = self.client.post(url, {
                'username': 'Renamed', 'role': Role.EMPLOYEE, 'is_active': 'on',
            })
        self.assertEqual(response.status_code, 302)
        sql = [q['sql'] for q in queries]
        rows = next(q for q in sql if '"identity_user"' in q and 'ORDER BY' in q)
        self.assertIn(' OR ', rows)
        self.assertIn(f'"identity_user"."id" = {self.employee.pk}', rows)
        lock.assert_called_once_with('identity.username', 'Renamed')
        self.assertLessEqual(lock_positions[0], sql.index(rows))

    def test_usernames_checked_after_normalization_and_unchanged_user_can_save(self):
        self.client.force_login(self.admin)
        url = reverse('identity:user_update', args=[self.employee.pk])
        data = {'username': self.employee.username, 'role': Role.EMPLOYEE, 'is_active': 'on'}
        self.assertEqual(self.client.post(url, data).status_code, 302)
        User.objects.create_user(username='Ömer')
        for duplicate in ('ömer', 'ＰＷ_MANAGER'):
            with self.subTest(duplicate=duplicate):
                response = self.client.post(url, {**data, 'username': duplicate})
                self.assertEqual(response.status_code, 200)
                self.assertIn('username', response.context['form'].errors)

    def test_admin_password_reset_permissions_self_redirect_link_and_weak_password(self):
        reset_url = reverse('identity:user_password_reset', kwargs={'pk': self.employee.pk})
        self_reset_url = reverse('identity:user_password_reset', kwargs={'pk': self.admin.pk})

        # Non-admin receives 403.
        self.client.force_login(self.manager)
        self.assertEqual(self.client.get(reset_url).status_code, 403)
        self.assertEqual(
            self.client.post(reset_url, {'new_password1': 'Nw9#ResetValid!55', 'new_password2': 'Nw9#ResetValid!55'}).status_code,
            403,
        )

        # Link shown on user_detail for other users, hidden on own user_detail.
        self.client.force_login(self.admin)
        other_detail = self.client.get(reverse('identity:user_detail', kwargs={'pk': self.employee.pk}))
        self.assertContains(other_detail, reset_url)
        own_detail = self.client.get(reverse('identity:user_detail', kwargs={'pk': self.admin.pk}))
        self.assertNotContains(own_detail, self_reset_url)

        # Admin opening own reset URL is redirected to profile on GET and POST.
        self.assertRedirects(self.client.get(self_reset_url), reverse('identity:profile'))
        self_post = self.client.post(
            self_reset_url,
            {'new_password1': 'Nw9#ResetValid!55', 'new_password2': 'Nw9#ResetValid!55'},
        )
        self.assertRedirects(self_post, reverse('identity:profile'))
        self.admin.refresh_from_db()
        self.assertTrue(self.admin.check_password('StrongPassword!23'))

        # Weak password rejected.
        for weak in ('12345678', 'password', 'pw_employee12'):
            weak_resp = self.client.post(reset_url, {'new_password1': weak, 'new_password2': weak})
            self.assertEqual(weak_resp.status_code, 200)
            self.assertTrue(weak_resp.context['form'].errors)
        self.employee.refresh_from_db()
        self.assertTrue(self.employee.check_password('OldValidPassword!11'))

    def test_admin_password_reset_locks_row_saves_only_password_invalidates_session_and_audits(self):
        reset_url = reverse('identity:user_password_reset', kwargs={'pk': self.employee.pk})
        target_client = self.client_class()
        target_client.force_login(self.employee)
        self.assertEqual(target_client.get(reverse('identity:profile')).status_code, 200)

        self.client.force_login(self.admin)
        new_pw = 'Nw9#ResetValid!55'

        in_atomic = []
        orig_sfu = User.objects.select_for_update

        def tracked_sfu(*args, **kwargs):
            in_atomic.append((connection.in_atomic_block, kwargs))
            return orig_sfu(*args, **kwargs)

        orig_save = User.save
        seen_update_fields = []

        def tracked_save(instance, *args, **kwargs):
            uf = kwargs.get('update_fields')
            seen_update_fields.append(list(uf) if uf is not None else None)
            User.objects.filter(pk=instance.pk).update(first_name='ConcurrentKeep')
            return orig_save(instance, *args, **kwargs)

        with patch.object(User.objects, 'select_for_update', side_effect=tracked_sfu), \
                patch.object(User, 'save', autospec=True, side_effect=tracked_save):
            resp = self.client.post(reset_url, {'new_password1': new_pw, 'new_password2': new_pw})

        self.assertEqual(resp.status_code, 302)
        self.assertEqual(in_atomic, [(True, {'of': ('self',)})])
        self.assertEqual(seen_update_fields, [['password']])
        self.assertNotIn(new_pw, ' '.join(str(m) for m in get_messages(resp.wsgi_request)))

        # Target's existing session no longer works.
        after_profile = target_client.get(reverse('identity:profile'))
        self.assertEqual(after_profile.status_code, 302)
        self.assertIn(reverse('identity:login'), after_profile['Location'])

        log = AuditLog.objects.filter(category=AuditLog.Category.AUTH).first()
        self.assertIsNotNone(log)
        self.assertEqual(log.actor, self.admin)
        self.assertIn('pw_employee', log.action)
        self.assertNotIn(new_pw, log.action)
        self.assertNotIn(new_pw, log.target_repr)

        # Old password fails, new password works, concurrent field preserved.
        self.employee.refresh_from_db()
        self.assertEqual(self.employee.first_name, 'ConcurrentKeep')
        login_url = reverse('identity:login')
        bad_login = target_client.post(
            login_url,
            {'username': 'pw_employee', 'password': 'OldValidPassword!11'},
        )
        self.assertEqual(bad_login.status_code, 200)
        self.assertNotIn('_auth_user_id', target_client.session)
        good_login = target_client.post(
            login_url,
            {'username': 'pw_employee', 'password': new_pw},
        )
        self.assertEqual(good_login.status_code, 302)
        self.assertIn('_auth_user_id', target_client.session)

    def test_user_create_and_update_forms_enforce_case_insensitive_username_and_phone_format(self):
        for colliding in ('PW_EMPLOYEE', 'Pw_Employee'):
            create_form = UserCreateForm(data={
                'username': colliding,
                'first_name': 'Dup',
                'last_name': 'User',
                'email': 'dup@example.com',
                'phone': '05551234567',
                'role': Role.EMPLOYEE,
                'password': 'Zx9!UniquePass#42',
            })
            self.assertFalse(create_form.is_valid())
            self.assertIn('username', create_form.errors)

            update_other = UserUpdateForm(
                data={
                    'username': colliding,
                    'first_name': 'Mgr',
                    'last_name': 'User',
                    'email': 'mgr@example.com',
                    'phone': '05551234567',
                    'role': Role.MANAGER,
                    'department': '',
                    'is_active': True,
                },
                instance=self.manager,
            )
            self.assertFalse(update_other.is_valid())
            self.assertIn('username', update_other.errors)

        # Updating a user's own username case is allowed and phone is normalized.
        update_self = UserUpdateForm(
            data={
                'username': 'PW_Employee',
                'first_name': 'Zeynep',
                'last_name': 'Arslan',
                'email': 'zeynep@example.com',
                'phone': '0532 111 22 33',
                'role': Role.EMPLOYEE,
                'department': '',
                'is_active': True,
            },
            instance=self.employee,
        )
        self.assertTrue(update_self.is_valid(), update_self.errors)
        self.assertEqual(update_self.cleaned_data['phone'], '05321112233')

        for bad_phone in ('12345', '15551112233'):
            bad_create = UserCreateForm(data={
                'username': 'fresh_phone_user',
                'first_name': 'Fresh',
                'last_name': 'User',
                'email': 'fresh@example.com',
                'phone': bad_phone,
                'role': Role.EMPLOYEE,
                'password': 'Zx9!UniquePass#42',
            })
            self.assertFalse(bad_create.is_valid())
            self.assertIn('phone', bad_create.errors)

            bad_update = UserUpdateForm(
                data={
                    'username': self.employee.username,
                    'first_name': 'Zeynep',
                    'last_name': 'Arslan',
                    'email': 'zeynep@example.com',
                    'phone': bad_phone,
                    'role': Role.EMPLOYEE,
                    'department': '',
                    'is_active': True,
                },
                instance=self.employee,
            )
            self.assertFalse(bad_update.is_valid())
            self.assertIn('phone', bad_update.errors)

    def test_user_update_audit_records_old_and_new_role_and_is_active_when_changed(self):
        target = User.objects.create_user(
            username='audit_upd_target',
            password='StrongPassword!23',
            role=Role.EMPLOYEE,
            is_active=True,
        )
        self.client.force_login(self.admin)
        url = reverse('identity:user_update', kwargs={'pk': target.pk})

        AuditLog.objects.all().delete()
        resp = self.client.post(url, {
            'username': target.username,
            'first_name': 'Changed',
            'last_name': 'User',
            'email': 'changed@example.com',
            'phone': '',
            'role': Role.AGENT,
            'department': '',
        })
        self.assertEqual(resp.status_code, 302)
        log = AuditLog.objects.get(category=AuditLog.Category.USER)
        self.assertIn('EMPLOYEE', log.action)
        self.assertIn('AGENT', log.action)
        self.assertIn('True', log.action)
        self.assertIn('False', log.action)

        AuditLog.objects.all().delete()
        resp2 = self.client.post(url, {
            'username': target.username,
            'first_name': 'OnlyName',
            'last_name': 'User',
            'email': 'changed@example.com',
            'phone': '',
            'role': Role.AGENT,
            'department': '',
        })
        self.assertEqual(resp2.status_code, 302)
        log2 = AuditLog.objects.get(category=AuditLog.Category.USER)
        self.assertEqual(log2.action, f'Kullanıcı güncellendi: {target.username}')

    def test_bulk_approve_and_deactivate_lock_in_pk_order_and_write_per_user_audit_atomically(self):
        users = [
            User.objects.create_user(
                username=f'bulk_audit_user_{i}',
                password='StrongPassword!23',
                role=Role.EMPLOYEE,
                is_active=False,
            )
            for i in range(3)
        ]
        expected_pks = sorted(u.pk for u in users)
        reversed_ids = [str(pk) for pk in reversed(expected_pks)]

        self.client.force_login(self.admin)
        bulk_url = reverse('identity:user_bulk_action')

        # Atomicity on bulk approve failure mid-loop.
        call_counter = {'n': 0}
        real_audit = importlib.import_module('identity.views').audit_log

        def fail_on_second(*args, **kwargs):
            call_counter['n'] += 1
            if call_counter['n'] == 2:
                raise DatabaseError('mid-bulk failure')
            return real_audit(*args, **kwargs)

        with patch('identity.views.audit_log', side_effect=fail_on_second):
            with self.assertRaises(DatabaseError):
                self.client.post(bulk_url, {'action': 'approve', 'user_ids': reversed_ids})
        self.assertTrue(all(not User.objects.get(pk=u.pk).is_active for u in users))
        self.assertFalse(AuditLog.objects.exists())

        # Successful bulk approve locks in pk order and writes one entry per affected user.
        AuditLog.objects.all().delete()
        in_atomic = []
        orig_sfu = User.objects.select_for_update

        def track_sfu(*args, **kwargs):
            in_atomic.append((connection.in_atomic_block, kwargs))
            return orig_sfu(*args, **kwargs)

        recorded_targets = []

        def record_audit(*args, **kwargs):
            recorded_targets.append(kwargs['target'].pk)
            return real_audit(*args, **kwargs)

        with patch.object(User.objects, 'select_for_update', side_effect=track_sfu), \
                patch('identity.views.audit_log', side_effect=record_audit):
            approve_resp = self.client.post(bulk_url, {'action': 'approve', 'user_ids': reversed_ids})
        self.assertEqual(approve_resp.status_code, 302)
        self.assertEqual(in_atomic, [(True, {'of': ('self',)})])
        self.assertEqual(recorded_targets, expected_pks)

        approve_logs = list(AuditLog.objects.filter(category=AuditLog.Category.USER))
        self.assertEqual(len(approve_logs), 3)
        for u in users:
            u.refresh_from_db()
            self.assertTrue(u.is_active)
            matching = [entry for entry in approve_logs if u.username in entry.action]
            self.assertEqual(len(matching), 1)
            self.assertEqual(matching[0].target_repr, str(u))

        # Atomicity on bulk deactivate failure mid-loop.
        call_counter['n'] = 0
        with patch('identity.views.audit_log', side_effect=fail_on_second):
            with self.assertRaises(DatabaseError):
                self.client.post(bulk_url, {'action': 'deactivate', 'user_ids': reversed_ids})
        self.assertTrue(all(User.objects.get(pk=u.pk).is_active for u in users))
        self.assertEqual(AuditLog.objects.count(), 3)

        # Successful bulk deactivate locks in pk order and writes one entry per affected user.
        AuditLog.objects.all().delete()
        in_atomic.clear()
        recorded_targets.clear()
        with patch.object(User.objects, 'select_for_update', side_effect=track_sfu), \
                patch('identity.views.audit_log', side_effect=record_audit):
            deact_resp = self.client.post(bulk_url, {'action': 'deactivate', 'user_ids': reversed_ids})
        self.assertEqual(deact_resp.status_code, 302)
        self.assertEqual(in_atomic, [(True, {'of': ('self',), 'no_key': True})])
        self.assertEqual(recorded_targets, expected_pks)

        deact_logs = list(AuditLog.objects.filter(category=AuditLog.Category.USER))
        self.assertEqual(len(deact_logs), 3)
        for u in users:
            u.refresh_from_db()
            self.assertFalse(u.is_active)
            matching = [entry for entry in deact_logs if u.username in entry.action]
            self.assertEqual(len(matching), 1)
            self.assertEqual(matching[0].target_repr, str(u))

    def test_profile_deactivate_requires_password_and_uses_deactivation_wording(self):
        victim = User.objects.create_user(
            username='self_deact_user',
            password='MyCurrentPassword!88',
            role=Role.EMPLOYEE,
            is_active=True,
        )
        self.client.force_login(victim)

        profile_resp = self.client.get(reverse('identity:profile'))
        self.assertEqual(profile_resp.status_code, 200)
        self.assertContains(profile_resp, 'name="password"')
        self.assertContains(profile_resp, 'Hesabımı Deaktif Et')
        self.assertNotContains(profile_resp, 'Hesabımı Sil')

        AuditLog.objects.all().delete()
        for bad_payload in ({}, {'password': ''}, {'password': 'WrongPassword!00'}):
            bad_resp = self.client.post(reverse('identity:profile_delete'), bad_payload)
            self.assertRedirects(bad_resp, reverse('identity:profile'))
            victim.refresh_from_db()
            self.assertTrue(victim.is_active)
            self.assertIn('_auth_user_id', self.client.session)
            msgs = [m.message for m in get_messages(bad_resp.wsgi_request)]
            self.assertTrue(msgs)
        self.assertEqual(AuditLog.objects.filter(category=AuditLog.Category.USER).count(), 0)
        self.assertEqual(
            list(AuditLog.objects.filter(category=AuditLog.Category.AUTH).values_list('action', flat=True)),
            [PROFILE_DELETE_FAILED_ACTION],
        )

        ok_resp = self.client.post(
            reverse('identity:profile_delete'),
            {'password': 'MyCurrentPassword!88'},
        )
        self.assertEqual(ok_resp.status_code, 302)
        self.assertEqual(ok_resp['Location'], reverse('identity:login'))
        victim.refresh_from_db()
        self.assertFalse(victim.is_active)
        self.assertNotIn('_auth_user_id', self.client.session)
        final_msgs = [m.message for m in get_messages(ok_resp.wsgi_request)]
        self.assertTrue(any('deaktif edildi' in m for m in final_msgs))
        self.assertFalse(any('silindi' in m for m in final_msgs))
        self.assertEqual(AuditLog.objects.filter(category=AuditLog.Category.USER).count(), 1)

    def test_user_save_handles_iterators_and_promotes_superusers_on_partial_save(self):
        self.employee.first_name = 'Updated'
        self.employee.save(update_fields=iter(['first_name']))
        self.employee.refresh_from_db()
        self.assertEqual(self.employee.first_name, 'Updated')
        self.employee.is_superuser = True
        self.employee.role = Role.ADMIN
        self.employee.save(update_fields=['is_superuser'])
        self.employee.refresh_from_db()
        self.assertEqual(self.employee.role, Role.ADMIN)
        self.assertTrue(self.employee.is_staff)

    def test_user_save_clears_is_staff_for_non_superuser_leaving_admin_including_update_fields(self):
        staff_user = User.objects.create_user(
            username='former_admin',
            password='StrongPassword!23',
            role=Role.ADMIN,
        )
        self.assertTrue(staff_user.is_staff)

        staff_user.role = Role.MANAGER
        staff_user.save()
        staff_user.refresh_from_db()
        self.assertFalse(staff_user.is_staff)

        staff_user.role = Role.ADMIN
        staff_user.save(update_fields=['role'])
        staff_user.refresh_from_db()
        self.assertTrue(staff_user.is_staff)

        staff_user.role = Role.EMPLOYEE
        staff_user.save(update_fields=['role'])
        self.assertFalse(staff_user.is_staff)
        staff_user.refresh_from_db()
        self.assertFalse(staff_user.is_staff)

        superuser = User.objects.create_superuser(
            username='true_super',
            email='super@example.com',
            password='StrongPassword!23',
        )
        superuser.role = Role.EMPLOYEE
        superuser.save(update_fields=['role'])
        superuser.refresh_from_db()
        self.assertEqual(superuser.role, Role.ADMIN)
        self.assertTrue(superuser.is_staff)

    def test_new_template_strings_have_compiled_english_translations(self):
        with translation.override('en'):
            self.assertEqual(translation.gettext('Hesabımı Deaktif Et'), 'Deactivate My Account')
            self.assertEqual(
                translation.gettext('Hesabınızı deaktif etmek istediğinize emin misiniz?'),
                'Are you sure you want to deactivate your account?',
            )
            self.assertEqual(translation.gettext('Şifre Sıfırla'), 'Reset Password')
            self.assertEqual(translation.gettext('Kullanıcı Şifresini Sıfırla'), 'Reset User Password')
            self.assertEqual(
                translation.gettext(
                    'Bu işlem seçili kullanıcının şifresini değiştirir ve mevcut oturumlarını sonlandırır.'
                ),
                "This changes the selected user's password and ends their active sessions.",
            )
