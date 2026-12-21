from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.http import HttpResponse, HttpResponseForbidden
from django.shortcuts import redirect
from django.urls import reverse
from django.utils.translation import gettext as _
from django.views.generic import TemplateView

from identity.models import Role
from identity.permissions import ManagerOrAdminRequiredMixin
from tickets.models import Ticket

from . import exports
from .dashboard import build_dashboard
from .filters import ReportFilterForm

PDF_MAX_ROWS = 1000


class ReportDashboardView(ManagerOrAdminRequiredMixin, TemplateView):
    template_name = 'reports/dashboard.html'

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        user = self.request.user

        form = ReportFilterForm(self.request.GET or None, user=user)
        context['form'] = form
        context['is_admin'] = user.role == Role.ADMIN
        filters_invalid = form.is_bound and not form.is_valid()
        context['filters_invalid'] = filters_invalid
        if filters_invalid:
            context['base_query'] = ''
            return context

        ticket_qs = form.apply(Ticket.objects.all(), user)
        filters = form.safe_cleaned()
        context['base_query'] = form.as_ticket_query()
        context.update(build_dashboard(
            ticket_qs, user, granularity=form.get_granularity(),
            date_from=filters.get('date_from'), date_to=filters.get('date_to'),
        ))
        return context


def _dashboard_redirect(request):
    url = reverse('reports:dashboard')
    query = request.GET.urlencode()
    return redirect(f'{url}?{query}' if query else url)


def _export_tickets(request):
    if request.user.role not in (Role.MANAGER, Role.ADMIN):
        return None, HttpResponseForbidden('Bu rapora erişim yetkiniz bulunmamaktadır.')
    form = ReportFilterForm(request.GET or None, user=request.user)
    if form.is_bound and not form.is_valid():
        messages.error(
            request,
            _('Geçersiz filtre seçimi nedeniyle dışa aktarım yapılamadı.'),
        )
        return None, _dashboard_redirect(request)
    return form.apply(Ticket.objects.all(), request.user), None


def _export_rows(request):
    tickets, error_response = _export_tickets(request)
    if error_response is not None:
        return None, error_response
    return exports.ticket_export_rows(tickets), None


@login_required
def export_csv(request):
    rows, error_response = _export_rows(request)
    if error_response is not None:
        return error_response
    response = HttpResponse(content_type='text/csv; charset=utf-8')
    response['Content-Disposition'] = 'attachment; filename="bilet_raporu.csv"'
    exports.write_csv(response, rows)
    return response


@login_required
def export_excel(request):
    rows, error_response = _export_rows(request)
    if error_response is not None:
        return error_response
    response = HttpResponse(
        content_type='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
    )
    response['Content-Disposition'] = 'attachment; filename="bilet_raporu.xlsx"'
    exports.write_excel(response, rows)
    return response


@login_required
def export_pdf(request):
    tickets, error_response = _export_tickets(request)
    if error_response is not None:
        return error_response
    if tickets.count() > PDF_MAX_ROWS:
        messages.error(
            request,
            _(
                'PDF dışa aktarımı en fazla %(limit)s kayıt destekler. '
                'Lütfen filtreleri daraltın veya CSV ya da Excel kullanın.'
            ) % {'limit': PDF_MAX_ROWS},
        )
        return _dashboard_redirect(request)
    rows = exports.ticket_export_rows(tickets)
    response = HttpResponse(content_type='application/pdf')
    response['Content-Disposition'] = 'attachment; filename="bilet_raporu.pdf"'
    exports.write_pdf(response, rows, base_url=request.build_absolute_uri('/'))
    return response
