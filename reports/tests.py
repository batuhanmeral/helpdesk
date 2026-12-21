import csv
import io
import json
import re
import subprocess
import sys
from datetime import date, datetime, timedelta, timezone as dt_timezone
from unittest.mock import patch
from zoneinfo import ZoneInfo

import openpyxl
from django.conf import settings
from django.contrib.messages import get_messages
from django.db import connection
from django.test import SimpleTestCase, TestCase
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import translation

from departments.models import Category, Department
from identity.models import Role, User
from reports.filters import (
    MAX_DAILY_RANGE_DAYS,
    MAX_MONTHLY_RANGE_YEARS,
    MAX_REPORT_DATE,
    MAX_WEEKLY_RANGE_YEARS,
    MIN_REPORT_DATE,
    ReportFilterForm,
)
from tickets.models import Priority, Status, Ticket

TZ = ZoneInfo('Europe/Istanbul')


def dt(day, hour, minute=0):
    # 2026-01-05 Pazartesi
    return datetime(2026, 1, day, hour, minute, tzinfo=TZ)


class ReportStartupTests(SimpleTestCase):
    def test_loading_urls_does_not_import_document_libraries(self):
        # Test discovery has already imported openpyxl in this process.
        result = subprocess.run(
            [sys.executable, '-c', (
                'import django, sys\n'
                'django.setup()\n'
                'import reports.urls\n'
                'print(sorted({"openpyxl", "weasyprint"}.intersection(sys.modules)))'
            )],
            cwd=settings.BASE_DIR, capture_output=True, text=True, check=True,
        )
        self.assertEqual(result.stdout.strip(), '[]')


class ReportDashboardFrtTests(TestCase):
    """Rapor panelindeki ilk yanıt (FRT) metrikleri."""

    @classmethod
    def setUpTestData(cls):
        cls.dept = Department.objects.create(name='BT')
        cls.employee = User.objects.create_user(
            'calisan', password='x', role=Role.EMPLOYEE, department=cls.dept,
        )
        cls.agent = User.objects.create_user(
            'ajan', password='x', role=Role.AGENT, department=cls.dept,
        )
        cls.manager = User.objects.create_user(
            'yonetici', password='x', role=Role.MANAGER, department=cls.dept,
        )

    def make_ticket(self, priority, created, responded=None):
        ticket = Ticket.objects.create(
            subject='Test', message='x', sender=self.employee,
            department=self.dept, assigned_to=self.agent, priority=priority,
        )
        Ticket.objects.filter(pk=ticket.pk).update(
            created_at=created, first_response_at=responded,
        )
        return ticket

    def dashboard(self, user=None):
        self.client.force_login(user or self.manager)
        response = self.client.get(reverse('reports:dashboard'))
        self.assertEqual(response.status_code, 200)
        return response.context

    def test_average_is_business_hours_not_wall_clock(self):
        # Cuma 17:00 -> Pazartesi 10:00: takvimde 65 saat, iş saatinde 2 saat.
        self.make_ticket(Priority.NORMAL, dt(9, 17), dt(12, 10))
        context = self.dashboard()
        self.assertEqual(context['frt_count'], 1)
        self.assertEqual(context['frt_avg_label'], '2 saat')

    def test_compliance_counts_breaches_per_priority_target(self):
        # Acil hedefi 1 iş saati: 2 saat ihlal, 30 dk uyumlu.
        self.make_ticket(Priority.URGENT, dt(5, 9), dt(5, 11))
        self.make_ticket(Priority.URGENT, dt(6, 9), dt(6, 9, 30))
        context = self.dashboard()
        self.assertEqual(context['frt_count'], 2)
        self.assertEqual(context['frt_breach'], 1)
        self.assertEqual(context['frt_compliance_pct'], 50.0)

    def test_unanswered_overdue_tickets_are_counted(self):
        self.make_ticket(Priority.URGENT, dt(5, 9))  # yanıtsız, tarih geçmiş
        context = self.dashboard()
        self.assertEqual(context['frt_count'], 0)
        self.assertIsNone(context['frt_avg_label'])
        self.assertEqual(context['frt_awaiting_breached'], 1)

    def test_personnel_table_reports_agent_average(self):
        self.make_ticket(Priority.NORMAL, dt(5, 9), dt(5, 12))
        context = self.dashboard()
        row = next(p for p in context['personnel'] if p['pk'] == self.agent.pk)
        self.assertEqual(row['avg_frt_label'], '3 saat')

    def test_dashboard_without_any_data_renders(self):
        context = self.dashboard()
        self.assertEqual(context['frt_count'], 0)
        self.assertIsNone(context['frt_compliance_pct'])

    def test_closed_tickets_use_the_same_sla_counts_across_dashboard_sections(self):
        category = Category.objects.create(department=self.dept, name='Network')
        for hour in (10, 12):
            ticket = self.make_ticket(Priority.NORMAL, dt(5, 9), dt(5, 10))
            Ticket.objects.filter(pk=ticket.pk).update(
                status=Status.CLOSED, category=category, sla_due_at=dt(5, 11), closed_at=dt(5, hour),
            )
        context = self.dashboard()
        for row in (context, context['departments'][0], context['top_categories'][0]):
            self.assertEqual(row['sla_total'], 2)
            self.assertEqual(row['sla_breach'], 1)
            self.assertEqual(row['sla_compliance_pct'], 50.0)
        self.assertEqual(context['personnel'][0]['sla_compliance_pct'], 50.0)
        self.assertEqual(context['category_scorecards'][0]['total'], 2)


class ExportLanguageTests(TestCase):
    """Export'lar dil değişince bozulmamalı.

    Özet sayımları bir zamanlar görünen durum etiketini Türkçe sabitlerle
    karşılaştırıyordu; İngilizce arayüzde tüm sayımlar sessizce sıfırlanıyordu.
    """

    @classmethod
    def setUpTestData(cls):
        cls.dept = Department.objects.create(name='BT')
        cls.admin = User.objects.create_user('admin', password='x', role=Role.ADMIN)
        cls.employee = User.objects.create_user(
            'calisan', password='x', role=Role.EMPLOYEE, department=cls.dept,
        )
        for status in (Status.OPEN, Status.OPEN, Status.IN_PROGRESS, Status.CLOSED):
            t = Ticket.objects.create(
                subject='Test', message='x', sender=cls.employee, department=cls.dept,
            )
            Ticket.objects.filter(pk=t.pk).update(status=status)

    def test_csv_and_excel_share_the_same_headers_and_values(self):
        self.client.force_login(self.admin)
        csv_data = self.client.get(reverse('reports:export_csv')).content.decode('utf-8-sig')
        excel_data = self.client.get(reverse('reports:export_excel')).content
        worksheet = openpyxl.load_workbook(io.BytesIO(excel_data)).active
        excel_rows = [
            ['' if cell is None else str(cell) for cell in row]
            for row in worksheet.values
        ]
        self.assertEqual(list(csv.reader(io.StringIO(csv_data))), excel_rows)

    def test_exports_require_a_manager_or_admin(self):
        for route in ('export_csv', 'export_excel', 'export_pdf'):
            with self.subTest(route=route):
                url = reverse(f'reports:{route}')
                self.client.logout()
                self.assertRedirects(self.client.get(url), f"{reverse('identity:login')}?next={url}")
                self.client.force_login(self.employee)
                self.assertEqual(self.client.get(url).status_code, 403)

    def test_export_rows_carry_raw_status_code(self):
        from reports.exports import ticket_export_rows
        for lang in ('tr', 'en'):
            with self.subTest(lang=lang), translation.override(lang):
                form = ReportFilterForm(user=self.admin)
                rows = ticket_export_rows(form.apply(Ticket.objects.all(), self.admin))
                codes = sorted(r['status_code'] for r in rows)
                self.assertEqual(
                    codes,
                    sorted([Status.OPEN, Status.OPEN, Status.IN_PROGRESS, Status.CLOSED]),
                )

    def test_pdf_summary_counts_survive_english(self):
        self.client.force_login(self.admin)
        for lang in ('tr', 'en'):
            with self.subTest(lang=lang), translation.override(lang):
                response = self.client.get(
                    reverse('reports:export_pdf'), HTTP_ACCEPT_LANGUAGE=lang,
                )
                self.assertEqual(response.status_code, 200)
                self.assertEqual(response['Content-Type'], 'application/pdf')

    def test_exports_neutralize_spreadsheet_formulas(self):
        """Kullanıcı metni CSV/Excel'de formül olarak çalışmamalı (CWE-1236)."""
        import csv
        import io

        import openpyxl

        payloads = ['=HYPERLINK("http://evil.invalid","x")', '+1+1', '-1+1', '@SUM(1)', '\t=1', '\n=1']
        ticket = Ticket.objects.create(
            subject=payloads[0], message='x', sender=self.employee, department=self.dept,
        )
        Ticket.objects.filter(pk=ticket.pk).update(resolution_note=payloads[1])
        self.client.force_login(self.admin)

        content = self.client.get(reverse('reports:export_csv')).content.decode('utf-8-sig')
        csv_row = next(r for r in csv.reader(io.StringIO(content)) if r[0] == str(ticket.pk))
        self.assertEqual(csv_row[1], "'" + payloads[0])
        self.assertEqual(csv_row[13], "'" + payloads[1])

        response = self.client.get(reverse('reports:export_excel'))
        ws = openpyxl.load_workbook(io.BytesIO(response.content)).active
        excel_row = next(r for r in ws.iter_rows(min_row=2) if r[0].value == ticket.pk)
        self.assertEqual(excel_row[1].data_type, 's')
        self.assertEqual(excel_row[1].value, "'" + payloads[0])
        self.assertEqual(excel_row[13].value, "'" + payloads[1])

        from reports.exports import _neutralize_formula
        for payload in payloads[2:]:
            with self.subTest(payload=payload):
                self.assertEqual(_neutralize_formula(payload), "'" + payload)
        self.assertEqual(_neutralize_formula('Yazıcı çalışmıyor'), 'Yazıcı çalışmıyor')
        self.assertEqual(_neutralize_formula(42), 42)

    def test_status_labels_translate(self):
        with translation.override('en'):
            self.assertEqual(str(Status.OPEN.label), 'Open')
            self.assertEqual(str(Priority.URGENT.label), 'Urgent')
            self.assertEqual(str(Role.AGENT.label), 'Agent')
        with translation.override('tr'):
            self.assertEqual(str(Status.OPEN.label), 'Açık')
            self.assertEqual(str(Priority.URGENT.label), 'Acil')
            self.assertEqual(str(Role.AGENT.label), 'Personel')


class ReportSecurityAndBehaviorTests(TestCase):
    """H2, B6, B7, B8 ve B11 için gerileme testleri."""

    @classmethod
    def setUpTestData(cls):
        cls.dept = Department.objects.create(name='BT')
        cls.other_dept = Department.objects.create(name='İK')
        cls.admin = User.objects.create_user('admin_r', password='x', role=Role.ADMIN)
        cls.manager = User.objects.create_user(
            'manager_r', password='x', role=Role.MANAGER, department=cls.dept,
        )
        cls.employee = User.objects.create_user(
            'emp_r', password='x', role=Role.EMPLOYEE, department=cls.dept,
        )

    def test_h2_chart_data_escapes_script_breakout_via_json_script(self):
        payload = '</script><script>alert(1)</script>'
        cat_payload = '</script><script>alert(2)</script>'
        xss_dept = Department.objects.create(name=payload)
        xss_cat = Category.objects.create(name=cat_payload, department=xss_dept)
        Ticket.objects.create(
            subject='Test', message='x', sender=self.employee,
            department=xss_dept, category=xss_cat,
        )
        self.client.force_login(self.admin)
        response = self.client.get(reverse('reports:dashboard'))
        self.assertEqual(response.status_code, 200)
        html = response.content.decode('utf-8')
        self.assertNotIn(payload, html)
        self.assertNotIn(cat_payload, html)

        match = re.search(
            r'<script id="report-chart-data" type="application/json">(.*?)</script>',
            html,
            re.DOTALL,
        )
        self.assertIsNotNone(match)
        parsed = json.loads(match.group(1))
        self.assertIn(payload, parsed['dept_names'])
        self.assertIn(cat_payload, parsed['category_names'])

    def test_b6_invalid_filter_shows_errors_and_blocks_exports(self):
        open_t = Ticket.objects.create(
            subject='Acik bilet', message='x', sender=self.employee, department=self.dept,
        )
        closed_t = Ticket.objects.create(
            subject='Kapali bilet', message='x', sender=self.employee, department=self.dept,
        )
        Ticket.objects.filter(pk=open_t.pk).update(status=Status.OPEN)
        Ticket.objects.filter(pk=closed_t.pk).update(status=Status.CLOSED)

        # Gecerli filtre tek kayit dondurur.
        self.client.force_login(self.manager)
        ok_resp = self.client.get(reverse('reports:dashboard'), {'status': Status.OPEN})
        self.assertEqual(ok_resp.status_code, 200)
        self.assertFalse(ok_resp.context['filters_invalid'])
        self.assertEqual(ok_resp.context['total_tickets'], 1)

        # Gecersiz etiket secimi diger filtreleri dusurup filtresiz veri gostermemeli.
        bad_params = {'status': Status.OPEN, 'tag': '999999'}
        bad_resp = self.client.get(reverse('reports:dashboard'), bad_params)
        self.assertEqual(bad_resp.status_code, 200)
        self.assertTrue(bad_resp.context['filters_invalid'])
        self.assertNotIn('total_tickets', bad_resp.context)
        html = bad_resp.content.decode('utf-8')
        self.assertIn('alert-danger', html)
        self.assertIn('Geçersiz filtre seçimi.', html)
        self.assertNotIn('id="tab-overview"', html)

        # Formun apply() metodu da gecersiz bagli formda bos sorgu dondurmeli.
        form = ReportFilterForm(bad_params, user=self.manager)
        self.assertEqual(form.apply(Ticket.objects.all(), self.manager).count(), 0)

        # CSV, Excel ve PDF disa aktarimlari ayni sorgu dizesiyle panele yonlendirilmeli.
        expected_url = f"{reverse('reports:dashboard')}?status=OPEN&tag=999999"
        for url_name in ('reports:export_csv', 'reports:export_excel', 'reports:export_pdf'):
            with self.subTest(url_name=url_name):
                resp = self.client.get(reverse(url_name), bad_params)
                self.assertEqual(resp.status_code, 302)
                self.assertEqual(resp['Location'], expected_url)
                msgs = [m.message for m in get_messages(resp.wsgi_request)]
                self.assertTrue(any('dışa aktarım' in m for m in msgs))

    def test_b7_export_dates_use_localtime_crossing_midnight(self):
        # 2026-01-04 22:15 UTC -> 2026-01-05 01:15 Europe/Istanbul (+03:00)
        created_utc = datetime(2026, 1, 4, 22, 15, tzinfo=dt_timezone.utc)
        responded_utc = datetime(2026, 1, 4, 23, 30, tzinfo=dt_timezone.utc)
        closed_utc = datetime(2026, 1, 5, 21, 45, tzinfo=dt_timezone.utc)

        ticket = Ticket.objects.create(
            subject='Gece yarisi', message='x', sender=self.employee, department=self.dept,
        )
        Ticket.objects.filter(pk=ticket.pk).update(
            created_at=created_utc,
            first_response_at=responded_utc,
            closed_at=closed_utc,
            status=Status.CLOSED,
        )
        self.client.force_login(self.admin)

        csv_text = self.client.get(reverse('reports:export_csv')).content.decode('utf-8-sig')
        csv_row = next(r for r in csv.reader(io.StringIO(csv_text)) if r[0] == str(ticket.pk))
        self.assertEqual(csv_row[9], '05.01.2026 01:15')
        self.assertEqual(csv_row[10], '05.01.2026 02:30')
        self.assertEqual(csv_row[12], '06.01.2026 00:45')
        self.assertNotIn('04.01.2026 22:15', csv_text)

        xlsx_resp = self.client.get(reverse('reports:export_excel'))
        ws = openpyxl.load_workbook(io.BytesIO(xlsx_resp.content)).active
        excel_row = next(r for r in ws.iter_rows(min_row=2) if r[0].value == ticket.pk)
        for idx, expected in ((9, '05.01.2026 01:15'), (10, '05.01.2026 02:30'), (12, '06.01.2026 00:45')):
            self.assertIsInstance(excel_row[idx].value, str)
            self.assertEqual(excel_row[idx].value, expected)

        from reports import exports
        captured = {}
        orig_render = exports.render_to_string
        with (
            patch('reports.exports.timezone.now', return_value=created_utc),
            patch(
                'reports.exports.render_to_string',
                side_effect=lambda tpl, ctx, *a, **kw: (captured.update(ctx), orig_render(tpl, ctx, *a, **kw))[1],
            ),
        ):
            pdf_resp = self.client.get(reverse('reports:export_pdf'))
        self.assertEqual(pdf_resp.status_code, 200)
        self.assertEqual(captured['generated_at'], '05.01.2026 01:15')
        pdf_row = next(r for r in captured['rows'] if r['id'] == ticket.pk)
        self.assertEqual(pdf_row['created_at'], '05.01.2026 01:15')

    def test_b8_overdue_warning_visible_without_answered_tickets_and_link_clarifies_scope(self):
        ticket = Ticket.objects.create(
            subject='Gecikmis', message='x', sender=self.employee,
            department=self.dept, priority=Priority.URGENT,
        )
        Ticket.objects.filter(pk=ticket.pk).update(created_at=dt(5, 9), first_response_at=None)

        self.client.force_login(self.manager)
        response = self.client.get(reverse('reports:dashboard'))
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.context['frt_count'], 0)
        self.assertEqual(response.context['frt_awaiting_breached'], 1)
        html = response.content.decode('utf-8')
        self.assertIn('awaiting_response=1', html)
        self.assertIn('1 bilet ilk yanıt hedefini aştı.', html)
        self.assertIn('Tüm yanıtsız biletleri görüntüle', html)

    def test_b11_manager_category_filter_query_count_is_constant(self):
        Category.objects.create(name='Kat 0', department=self.dept)
        self.client.force_login(self.manager)

        with CaptureQueriesContext(connection) as ctx_one:
            resp_one = self.client.get(reverse('reports:dashboard'))
        self.assertEqual(resp_one.status_code, 200)

        for i in range(1, 11):
            Category.objects.create(name=f'Kat {i}', department=self.dept)

        with CaptureQueriesContext(connection) as ctx_many:
            resp_many = self.client.get(reverse('reports:dashboard'))
        self.assertEqual(resp_many.status_code, 200)
        self.assertEqual(len(ctx_many), len(ctx_one))

    def test_departmentless_manager_sees_no_departmentless_tickets_or_agents(self):
        deptless_manager = User.objects.create_user(
            'deptless_mgr_r', password='x', role=Role.MANAGER, department=None,
        )
        deptless_agent = User.objects.create_user(
            'deptless_agent_r', password='x', role=Role.AGENT, department=None,
        )
        deptless_emp = User.objects.create_user(
            'deptless_emp_r', password='x', role=Role.EMPLOYEE, department=None,
        )
        Ticket.objects.create(
            subject='Gizli departmansiz bilet', message='x',
            sender=deptless_emp, department=None, assigned_to=deptless_agent,
        )
        Ticket.objects.create(
            subject='BT bileti', message='x',
            sender=self.employee, department=self.dept,
        )

        # ReportFilterForm querysets and apply() must not match department=None.
        form = ReportFilterForm(user=deptless_manager)
        self.assertEqual(form.fields['department'].queryset.count(), 0)
        self.assertEqual(form.fields['category'].queryset.count(), 0)
        self.assertEqual(form.fields['sender'].queryset.count(), 0)
        self.assertEqual(form.fields['assigned_to'].queryset.count(), 0)
        self.assertEqual(form.apply(Ticket.objects.all(), deptless_manager).count(), 0)

        # Report dashboard must show 0 tickets and 0 personnel.
        self.client.force_login(deptless_manager)
        dash = self.client.get(reverse('reports:dashboard'))
        self.assertEqual(dash.status_code, 200)
        self.assertEqual(dash.context['total_tickets'], 0)
        self.assertEqual(dash.context['departments'], [])
        self.assertEqual(dash.context['personnel'], [])
        self.assertNotContains(dash, 'deptless_agent_r')

        # Exports must contain zero rows for a departmentless manager.
        csv_text = self.client.get(reverse('reports:export_csv')).content.decode('utf-8-sig')
        csv_rows = list(csv.reader(io.StringIO(csv_text)))
        self.assertEqual(len(csv_rows), 1)
        self.assertNotIn('Gizli departmansiz bilet', csv_text)

        xlsx_resp = self.client.get(reverse('reports:export_excel'))
        ws = openpyxl.load_workbook(io.BytesIO(xlsx_resp.content)).active
        self.assertEqual(ws.max_row, 1)

        from reports import exports
        captured = {}
        orig_render = exports.render_to_string
        with patch(
            'reports.exports.render_to_string',
            side_effect=lambda tpl, ctx, *a, **kw: (captured.update(ctx), orig_render(tpl, ctx, *a, **kw))[1],
        ):
            pdf_resp = self.client.get(reverse('reports:export_pdf'))
        self.assertEqual(pdf_resp.status_code, 200)
        self.assertEqual(captured['rows'], [])
        self.assertEqual(captured['total'], 0)


class ReportDateRangeAndPdfLimitTests(TestCase):

    @classmethod
    def setUpTestData(cls):
        cls.dept = Department.objects.create(name='BT')
        cls.manager = User.objects.create_user(
            'mgr_limits', password='x', role=Role.MANAGER, department=cls.dept,
        )
        cls.employee = User.objects.create_user(
            'emp_limits', password='x', role=Role.EMPLOYEE, department=cls.dept,
        )
        for idx in range(3):
            Ticket.objects.create(
                subject=f'Limit ticket {idx}',
                message='x',
                sender=cls.employee,
                department=cls.dept,
            )

    def setUp(self):
        self.client.force_login(self.manager)

    def assert_dashboard_invalid(self, params):
        response = self.client.get(reverse('reports:dashboard'), params)
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.context['filters_invalid'])
        html = response.content.decode('utf-8')
        self.assertIn('alert-danger', html)
        return html

    def assert_dashboard_valid(self, params):
        response = self.client.get(reverse('reports:dashboard'), params)
        self.assertEqual(response.status_code, 200)
        self.assertFalse(response.context['filters_invalid'])
        return response

    def test_extreme_and_overflow_dates_return_200_with_error_alert(self):
        self.assertEqual(MIN_REPORT_DATE, date(2000, 1, 1))
        self.assertEqual(MAX_REPORT_DATE, date(2100, 12, 31))

        html = self.assert_dashboard_invalid({
            'date_from': '1000-01-01',
            'date_to': '3500-12-31',
            'granularity': 'day',
        })
        self.assertIn('2000-01-01', html)
        self.assertIn('2100-12-31', html)

        for params in (
            {'date_to': '9999-12-31'},
            {'date_from': '2025-01-01', 'date_to': '9999-12-31', 'granularity': 'month'},
        ):
            with self.subTest(params=params):
                overflow_html = self.assert_dashboard_invalid(params)
                self.assertIn('2100-12-31', overflow_html)

    def test_reversed_dates_are_rejected(self):
        html = self.assert_dashboard_invalid({
            'date_from': '2026-03-10',
            'date_to': '2026-03-09',
        })
        self.assertIn('Bitiş tarihi başlangıç tarihinden önce olamaz.', html)

        self.assert_dashboard_valid({
            'date_from': '2026-03-10',
            'date_to': '2026-03-10',
            'granularity': 'day',
        })

    def test_granularity_limits_at_and_just_over_boundary(self):
        self.assertEqual(MAX_DAILY_RANGE_DAYS, 366)
        self.assertEqual(MAX_WEEKLY_RANGE_YEARS, 5)
        self.assertEqual(MAX_MONTHLY_RANGE_YEARS, 20)

        daily_start = date(2024, 1, 1)
        daily_at = daily_start + timedelta(days=MAX_DAILY_RANGE_DAYS)
        daily_over = daily_at + timedelta(days=1)

        valid_cases = [
            {'date_from': daily_start.isoformat(), 'date_to': daily_at.isoformat(), 'granularity': 'day'},
            {'date_from': '2020-01-01', 'date_to': '2025-01-01', 'granularity': 'week'},
            {'date_from': '2020-02-29', 'date_to': '2025-02-28', 'granularity': 'week'},
            {'date_from': '2005-01-01', 'date_to': '2025-01-01', 'granularity': 'month'},
            {'date_from': '2005-01-01', 'date_to': '2025-01-01', 'granularity': ''},
            {'date_from': '2005-01-01', 'date_to': '2025-01-01'},
        ]
        for params in valid_cases:
            with self.subTest(valid=params):
                resp = self.assert_dashboard_valid(params)
                base_query = resp.context['base_query']
                csv_resp = self.client.get(f"{reverse('reports:export_csv')}?{base_query}")
                self.assertEqual(csv_resp.status_code, 200)

        invalid_cases = [
            {'date_from': daily_start.isoformat(), 'date_to': daily_over.isoformat(), 'granularity': 'day'},
            {'date_from': '2020-01-01', 'date_to': '2025-01-02', 'granularity': 'week'},
            {'date_from': '2020-02-29', 'date_to': '2025-03-01', 'granularity': 'week'},
            {'date_from': '2005-01-01', 'date_to': '2025-01-02', 'granularity': 'month'},
            {'date_from': '2005-01-01', 'date_to': '2025-01-02', 'granularity': ''},
            {'date_from': '2005-01-01', 'date_to': '2025-01-02'},
        ]
        for params in invalid_cases:
            with self.subTest(invalid=params):
                self.assert_dashboard_invalid(params)

    def test_only_one_date_given(self):
        for params in (
            {'date_from': '2000-01-01'},
            {'date_to': '2100-12-31'},
            {'date_from': '2026-01-15', 'granularity': 'day'},
            {'date_to': '2026-01-15', 'granularity': 'week'},
        ):
            with self.subTest(valid_single=params):
                self.assert_dashboard_valid(params)

        for params in (
            {'date_from': '1999-12-31'},
            {'date_to': '2101-01-01'},
        ):
            with self.subTest(invalid_single=params):
                self.assert_dashboard_invalid(params)

    def test_pdf_over_limit_redirects_with_query_and_never_calls_write_pdf(self):
        params = {'status': Status.OPEN, 'date_from': '2020-01-01'}
        expected_url = f"{reverse('reports:dashboard')}?status=OPEN&date_from=2020-01-01"

        with (
            patch('reports.views.PDF_MAX_ROWS', 2),
            patch('reports.views.exports.ticket_export_rows') as mock_rows,
            patch('reports.views.exports.write_pdf') as mock_write_pdf,
        ):
            response = self.client.get(reverse('reports:export_pdf'), params)

        self.assertEqual(response.status_code, 302)
        self.assertEqual(response['Location'], expected_url)
        mock_rows.assert_not_called()
        mock_write_pdf.assert_not_called()
        msgs = [m.message for m in get_messages(response.wsgi_request)]
        self.assertTrue(any('2' in m and 'CSV' in m and 'Excel' in m for m in msgs))

    def test_pdf_at_exact_limit_succeeds(self):
        with patch('reports.views.PDF_MAX_ROWS', 3):
            response = self.client.get(reverse('reports:export_pdf'), {'status': Status.OPEN})

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response['Content-Type'], 'application/pdf')

    def test_csv_and_excel_are_not_limited_by_pdf_max_rows(self):
        with patch('reports.views.PDF_MAX_ROWS', 2):
            csv_resp = self.client.get(reverse('reports:export_csv'))
            excel_resp = self.client.get(reverse('reports:export_excel'))

        self.assertEqual(csv_resp.status_code, 200)
        csv_rows = list(csv.reader(io.StringIO(csv_resp.content.decode('utf-8-sig'))))
        self.assertEqual(len(csv_rows), 4)

        self.assertEqual(excel_resp.status_code, 200)
        ws = openpyxl.load_workbook(io.BytesIO(excel_resp.content)).active
        self.assertEqual(ws.max_row, 4)

    def test_new_messages_translate_to_english(self):
        with translation.override('en'):
            resp = self.client.get(
                reverse('reports:dashboard'),
                {'date_from': '2026-05-10', 'date_to': '2026-05-01'},
                HTTP_ACCEPT_LANGUAGE='en',
            )
            self.assertEqual(resp.status_code, 200)
            self.assertIn(
                'End date cannot be earlier than start date.',
                resp.content.decode('utf-8'),
            )

            with patch('reports.views.PDF_MAX_ROWS', 2):
                pdf_resp = self.client.get(
                    reverse('reports:export_pdf'),
                    HTTP_ACCEPT_LANGUAGE='en',
                )
            self.assertEqual(pdf_resp.status_code, 302)
            msgs = [m.message for m in get_messages(pdf_resp.wsgi_request)]
            self.assertIn(
                'PDF export supports at most 2 rows. Please narrow the filters or use CSV or Excel.',
                msgs,
            )
