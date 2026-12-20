from django.test import TestCase
from django.urls import reverse

from departments.models import Category, Department
from identity.models import Role
from tickets.models import Priority, Status, Tag, Ticket

from .factories import TicketFactoryMixin


class DepartmentlessScopeAndFormStateTests(TicketFactoryMixin, TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.dept = Department.objects.create(name='Destek')
        cls.other_dept = Department.objects.create(name='Finans')
        cls.cat = Category.objects.create(name='Donanim', department=cls.dept)
        cls.other_cat = Category.objects.create(name='Fatura', department=cls.other_dept)
        cls.tag1 = Tag.objects.create(name='AcilEtiket', color='#dc3545')
        cls.tag2 = Tag.objects.create(name='DonanimEtiket', color='#0d6efd')
        cls.tag3 = Tag.objects.create(name='DigerEtiket', color='#198754')

        cls.deptless_emp = cls.create_user('dl_emp', Role.EMPLOYEE, None)
        cls.deptless_agent = cls.create_user('dl_agent', Role.AGENT, None)
        cls.deptless_other_agent = cls.create_user('dl_other_agent', Role.AGENT, None)
        cls.deptless_manager = cls.create_user('dl_manager', Role.MANAGER, None)
        cls.dept_agent = cls.create_user('d_agent', Role.AGENT, cls.dept)
        cls.dept_manager = cls.create_user('d_manager', Role.MANAGER, cls.dept)

    def test_for_department_helper_returns_none_for_null_and_filters_for_valid_dept(self):
        t_none = self.create_ticket(self.deptless_emp, department=None)
        t_dept = self.create_ticket(self.deptless_emp, department=self.dept)
        self.create_ticket(self.deptless_emp, department=self.other_dept)

        self.assertEqual(list(Ticket.objects.for_department(None)), [])
        self.assertEqual(list(Ticket.objects.for_department(self.dept)), [t_dept])
        self.assertEqual(list(Ticket.objects.for_department(self.dept.pk)), [t_dept])
        self.assertNotIn(t_none, Ticket.objects.for_department(None))

    def test_dashboard_hides_departmentless_tickets_and_personnel_from_departmentless_staff(self):
        other_open = self.create_ticket(
            self.deptless_emp, department=None, status=Status.OPEN,
        )
        other_in_prog = self.create_ticket(
            self.deptless_emp, department=None, status=Status.IN_PROGRESS,
            assigned_to=self.deptless_other_agent,
        )
        own_assigned = self.create_ticket(
            self.deptless_emp, department=self.dept, status=Status.IN_PROGRESS,
            assigned_to=self.deptless_agent,
        )
        own_history = self.create_ticket(
            self.deptless_agent, department=self.dept, status=Status.CLOSED,
        )

        # Departmentless agent sees 0 department tickets, but keeps own assigned and history.
        self.client.force_login(self.deptless_agent)
        agent_resp = self.client.get(reverse('home'))
        self.assertEqual(agent_resp.status_code, 200)
        self.assertEqual(agent_resp.context['dept_open'], 0)
        self.assertEqual(agent_resp.context['dept_in_progress'], 0)
        self.assertEqual(list(agent_resp.context['waiting_tickets']), [])
        self.assertNotIn(other_open, list(agent_resp.context['waiting_tickets']))
        self.assertEqual(list(agent_resp.context['my_assigned']), [own_assigned])
        self.assertEqual(list(agent_resp.context['my_history']), [own_history])

        # Departmentless manager sees 0 department tickets and empty personnel_load.
        self.client.force_login(self.deptless_manager)
        mgr_resp = self.client.get(reverse('home'))
        self.assertEqual(mgr_resp.status_code, 200)
        self.assertEqual(mgr_resp.context['dept_total'], 0)
        self.assertEqual(mgr_resp.context['dept_open'], 0)
        self.assertEqual(mgr_resp.context['dept_in_progress'], 0)
        self.assertEqual(list(mgr_resp.context['recent_tickets']), [])
        self.assertEqual(list(mgr_resp.context['personnel_load']), [])
        self.assertNotIn(other_in_prog, list(mgr_resp.context['recent_tickets']))

        # Staff with a department still see their department tickets and personnel_load.
        dept_open = self.create_ticket(self.deptless_emp, department=self.dept, status=Status.OPEN)
        self.client.force_login(self.dept_manager)
        dept_mgr_resp = self.client.get(reverse('home'))
        self.assertEqual(dept_mgr_resp.status_code, 200)
        self.assertIn(dept_open, list(dept_mgr_resp.context['recent_tickets']))
        self.assertIn(self.dept_agent, list(dept_mgr_resp.context['personnel_load']))

    def test_ticket_list_and_kanban_scope_departmentless_staff_and_filter_lists(self):
        foreign_deptless = self.create_ticket(
            self.deptless_emp, department=None, status=Status.OPEN,
        )
        own_agent_ticket = self.create_ticket(
            self.deptless_agent, department=self.dept, status=Status.OPEN,
        )
        own_mgr_ticket = self.create_ticket(
            self.deptless_manager, department=self.dept, status=Status.OPEN,
        )

        for staff, own_ticket in (
            (self.deptless_agent, own_agent_ticket),
            (self.deptless_manager, own_mgr_ticket),
        ):
            with self.subTest(user=staff.username):
                self.client.force_login(staff)
                list_resp = self.client.get(reverse('tickets:ticket_list'))
                self.assertEqual(list_resp.status_code, 200)
                tickets = list(list_resp.context['tickets'])
                self.assertEqual(tickets, [own_ticket])
                self.assertNotIn(foreign_deptless, tickets)
                self.assertEqual(list(list_resp.context['categories']), [])
                self.assertEqual(list(list_resp.context['filter_users']), [])
                self.assertEqual(list(list_resp.context['assignee_users']), [])

                kanban_resp = self.client.get(reverse('tickets:kanban'))
                self.assertEqual(kanban_resp.status_code, 200)
                open_cards = list(kanban_resp.context['open_tickets'])
                self.assertEqual(open_cards, [own_ticket])
                self.assertNotIn(foreign_deptless, open_cards)

    def _checkbox_tag_html(self, html, tag):
        import re
        match = re.search(rf'<input[^>]*id="tag_{tag.pk}"[^>]*>', html, re.DOTALL)
        self.assertIsNotNone(match, f'Checkbox for tag {tag.pk} not found')
        return match.group(0)

    def _select_option_html(self, html, select_id, value):
        import re
        sel_match = re.search(
            rf'<select[^>]*id="{select_id}"[^>]*>(.*?)</select>', html, re.DOTALL,
        )
        self.assertIsNotNone(sel_match, f'Select {select_id} not found')
        opt_match = re.search(
            rf'<option[^>]*value="{re.escape(str(value))}"[^>]*>', sel_match.group(1), re.DOTALL,
        )
        self.assertIsNotNone(opt_match, f'Option {value} in {select_id} not found')
        return opt_match.group(0)

    def test_ticket_create_form_preserves_tags_and_selects_after_error(self):
        self.client.force_login(self.deptless_emp)
        resp = self.client.post(reverse('tickets:ticket_create'), {
            'subject': '',  # triggers validation error
            'message': 'Detayli mesaj',
            'department': str(self.dept.pk),
            'category': str(self.cat.pk),
            'priority': Priority.HIGH,
            'tags': [str(self.tag1.pk), str(self.tag2.pk)],
        })
        self.assertEqual(resp.status_code, 200)
        html = resp.content.decode('utf-8')

        self.assertIn('checked', self._checkbox_tag_html(html, self.tag1))
        self.assertIn('checked', self._checkbox_tag_html(html, self.tag2))
        self.assertNotIn('checked', self._checkbox_tag_html(html, self.tag3))
        self.assertIn('selected', self._select_option_html(html, 'id_department', self.dept.pk))
        self.assertIn('selected', self._select_option_html(html, 'id_category', self.cat.pk))
        self.assertIn('selected', self._select_option_html(html, 'id_priority', Priority.HIGH))

    def test_ticket_update_form_preserves_tags_and_selects_unbound_and_bound(self):
        ticket = self.create_ticket(
            self.deptless_emp, department=self.dept, status=Status.OPEN,
            category=self.cat, priority=Priority.URGENT,
        )
        ticket.tags.set([self.tag1])
        self.client.force_login(self.deptless_emp)
        url = reverse('tickets:ticket_update', args=[ticket.pk])

        # Unbound GET shows existing tags and selects.
        get_resp = self.client.get(url)
        self.assertEqual(get_resp.status_code, 200)
        get_html = get_resp.content.decode('utf-8')
        self.assertIn('checked', self._checkbox_tag_html(get_html, self.tag1))
        self.assertNotIn('checked', self._checkbox_tag_html(get_html, self.tag2))
        self.assertIn('selected', self._select_option_html(get_html, 'id_department', self.dept.pk))
        self.assertIn('selected', self._select_option_html(get_html, 'id_category', self.cat.pk))
        self.assertIn('selected', self._select_option_html(get_html, 'id_priority', Priority.URGENT))

        # Bound POST with error preserves newly selected tags and selects.
        err_resp = self.client.post(url, {
            'subject': '',  # triggers validation error
            'message': 'Guncel mesaj',
            'department': str(self.dept.pk),
            'category': str(self.cat.pk),
            'priority': Priority.LOW,
            'tags': [str(self.tag1.pk), str(self.tag2.pk)],
        })
        self.assertEqual(err_resp.status_code, 200)
        err_html = err_resp.content.decode('utf-8')
        self.assertIn('checked', self._checkbox_tag_html(err_html, self.tag1))
        self.assertIn('checked', self._checkbox_tag_html(err_html, self.tag2))
        self.assertNotIn('checked', self._checkbox_tag_html(err_html, self.tag3))
        self.assertIn('selected', self._select_option_html(err_html, 'id_department', self.dept.pk))
        self.assertIn('selected', self._select_option_html(err_html, 'id_category', self.cat.pk))
        self.assertIn('selected', self._select_option_html(err_html, 'id_priority', Priority.LOW))

        # Bound POST with error where user unchecked all tags keeps them unchecked.
        clear_resp = self.client.post(url, {
            'subject': '',
            'message': 'Guncel mesaj',
            'department': str(self.dept.pk),
            'category': str(self.cat.pk),
            'priority': Priority.LOW,
        })
        self.assertEqual(clear_resp.status_code, 200)
        clear_html = clear_resp.content.decode('utf-8')
        self.assertNotIn('checked', self._checkbox_tag_html(clear_html, self.tag1))
        self.assertNotIn('checked', self._checkbox_tag_html(clear_html, self.tag2))
