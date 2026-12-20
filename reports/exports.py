"""Prepare report rows and write them to file-like objects."""

import csv
import os
import sys
from collections import Counter
from contextlib import ExitStack

from django.template.loader import render_to_string
from django.utils import timezone

from tickets.models import Status


def _format_local_dt(value):
    if value is None:
        return '\u2014'
    return timezone.localtime(value).strftime('%d.%m.%Y %H:%M')


def ticket_export_rows(ticket_qs):
    qs = ticket_qs.select_related(
        'sender', 'assigned_to', 'department', 'category',
    ).prefetch_related('tags').order_by('-created_at')

    rows = []
    for t in qs:
        rows.append({
            'id': t.pk,
            'subject': t.subject,
            # Summary counts use stable status codes across translations.
            'status_code': t.status,
            'status': t.get_status_display(),
            'priority': t.get_priority_display(),
            'department': t.department.name if t.department else '\u2014',
            'category': t.category.name if t.category else '\u2014',
            'tags': ', '.join([tag.name for tag in t.tags.all()]) if t.tags.all() else '\u2014',
            'sender': (t.sender.get_full_name() or t.sender.username) if t.sender else '\u2014',
            'assigned_to': (t.assigned_to.get_full_name() or t.assigned_to.username) if t.assigned_to else '\u2014',
            'created_at': _format_local_dt(t.created_at),
            'first_response_at': _format_local_dt(t.first_response_at),
            'first_response': t.first_response_label,
            'closed_at': _format_local_dt(t.closed_at),
            'resolution_note': t.resolution_note or '',
        })
    return rows


_FORMULA_PREFIXES = ('=', '+', '-', '@', '\t', '\r', '\n')


def _neutralize_formula(value):
    """Prefix user text that a spreadsheet would run as a formula (CWE-1236)."""
    if isinstance(value, str) and value.startswith(_FORMULA_PREFIXES):
        return "'" + value
    return value


# Field name, displayed heading and Excel column width, in export order.
_COLUMNS = (
    ('id', 'ID', 6),
    ('subject', 'Konu', 30),
    ('status', 'Durum', 10),
    ('priority', 'Öncelik', 10),
    ('department', 'Departman', 18),
    ('category', 'Kategori', 18),
    ('tags', 'Etiketler', 20),
    ('sender', 'Talep Sahibi', 20),
    ('assigned_to', 'Üstlenen Personel', 20),
    ('created_at', 'Oluşturulma', 18),
    ('first_response_at', 'İlk Yanıt Tarihi', 18),
    ('first_response', 'İlk Yanıt Süresi', 16),
    ('closed_at', 'Kapatılma', 18),
    ('resolution_note', 'Çözüm Notu', 40),
)


def _spreadsheet_values(row):
    return [_neutralize_formula(row[key]) for key, _, _ in _COLUMNS]


def write_csv(output, rows):
    output.write('\ufeff')
    writer = csv.writer(output)
    writer.writerow([heading for _, heading, _ in _COLUMNS])
    for row in rows:
        # _spreadsheet_values neutralizes every cell before it reaches the CSV writer.
        writer.writerow(_spreadsheet_values(row))  # nosemgrep: python.django.security.injection.csv-writer-injection.csv-writer-injection


def write_excel(output, rows):
    import openpyxl
    from openpyxl.styles import Alignment, Font, PatternFill

    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = 'Bilet Raporu'

    header_font = Font(bold=True, color='FFFFFF')
    header_fill = PatternFill(start_color='212529', end_color='212529', fill_type='solid')

    for col_idx, (_, header, width) in enumerate(_COLUMNS, 1):
        cell = ws.cell(row=1, column=col_idx, value=header)
        cell.font = header_font
        cell.fill = header_fill
        cell.alignment = Alignment(horizontal='center')
        ws.column_dimensions[openpyxl.utils.get_column_letter(col_idx)].width = width

    for row in rows:
        ws.append(_spreadsheet_values(row))
    wb.save(output)


def write_pdf(output, rows, *, base_url):
    counts = Counter(row['status_code'] for row in rows)
    html = render_to_string('reports/export_pdf.html', {
        'rows': rows,
        'total': len(rows),
        'open_count': counts[Status.OPEN],
        'in_progress_count': counts[Status.IN_PROGRESS],
        'resolved_count': counts[Status.RESOLVED],
        'closed_count': counts[Status.CLOSED],
        'escalated_count': counts[Status.ESCALATED],
        'generated_at': _format_local_dt(timezone.now()),
    })

    # On Windows the GTK libraries must be discoverable when WeasyPrint loads.
    with ExitStack() as stack:
        if sys.platform == 'win32':
            gtk_bin = os.environ.get('GTK_RUNTIME_DIR', r'C:\Program Files\GTK3-Runtime Win64\bin')
            if os.path.isdir(gtk_bin):
                stack.enter_context(os.add_dll_directory(gtk_bin))
        from weasyprint import HTML

        HTML(string=html, base_url=base_url).write_pdf(output)
