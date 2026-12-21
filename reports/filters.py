from datetime import date
from urllib.parse import urlencode

from django import forms
from django.utils.translation import gettext_lazy as _

from departments.models import Department, Category
from identity.models import User, Role
from tickets.models import Status, Priority, Tag


MIN_REPORT_DATE = date(2000, 1, 1)
MAX_REPORT_DATE = date(2100, 12, 31)
MAX_DAILY_RANGE_DAYS = 366
MAX_WEEKLY_RANGE_YEARS = 5
MAX_MONTHLY_RANGE_YEARS = 20

GRANULARITY_CHOICES = [
    ('day', 'Günlük'),
    ('week', 'Haftalık'),
    ('month', 'Aylık'),
]


def _add_years(value, years):
    try:
        return value.replace(year=value.year + years)
    except ValueError:
        return value.replace(year=value.year + years, day=28)


class ReportFilterForm(forms.Form):

    date_from = forms.DateField(
        required=False,
        label=_('Başlangıç'),
        widget=forms.DateInput(attrs={'type': 'date'}),
    )
    date_to = forms.DateField(
        required=False,
        label=_('Bitiş'),
        widget=forms.DateInput(attrs={'type': 'date'}),
    )
    department = forms.ModelChoiceField(queryset=Department.objects.none(), required=False)
    sender = forms.ModelChoiceField(queryset=User.objects.none(), required=False)
    assigned_to = forms.ModelChoiceField(queryset=User.objects.none(), required=False)
    category = forms.ModelChoiceField(queryset=Category.objects.none(), required=False)
    tag = forms.ModelChoiceField(queryset=Tag.objects.none(), required=False)
    priority = forms.ChoiceField(choices=[('', 'Tümü')] + list(Priority.choices), required=False)
    status = forms.ChoiceField(choices=[('', 'Tümü')] + list(Status.choices), required=False)
    granularity = forms.ChoiceField(choices=GRANULARITY_CHOICES, required=False, initial='month')

    def __init__(self, *args, user=None, **kwargs):
        super().__init__(*args, **kwargs)
        self.user = user

        if user is None or user.role == Role.ADMIN:
            self.fields['department'].queryset = Department.objects.order_by('name')
            self.fields['category'].queryset = (
                Category.objects.select_related('department').order_by('department__name', 'name')
            )
            self.fields['sender'].queryset = (
                User.objects.filter(is_active=True)
                .select_related('department')
                .order_by('department__name', 'first_name', 'last_name')
            )
            self.fields['assigned_to'].queryset = (
                User.objects.filter(is_active=True, role=Role.AGENT)
                .select_related('department')
                .order_by('department__name', 'first_name', 'last_name')
            )
        else:
            self.fields['department'].disabled = True
            if user.department_id:
                self.fields['department'].queryset = Department.objects.filter(pk=user.department_id)
                self.fields['department'].initial = user.department_id
                self.fields['category'].queryset = (
                    Category.objects.filter(department_id=user.department_id)
                    .select_related('department')
                    .order_by('name')
                )
                base_users = User.objects.filter(
                    is_active=True, department_id=user.department_id
                ).order_by('first_name', 'last_name')
                self.fields['sender'].queryset = base_users
                self.fields['assigned_to'].queryset = base_users.filter(role=Role.AGENT)
            else:
                self.fields['department'].queryset = Department.objects.none()
                self.fields['category'].queryset = Category.objects.none()
                self.fields['sender'].queryset = User.objects.none()
                self.fields['assigned_to'].queryset = User.objects.none()

        self.fields['tag'].queryset = Tag.objects.order_by('name')

    def _validate_date_bounds(self, value):
        if value is not None and not (MIN_REPORT_DATE <= value <= MAX_REPORT_DATE):
            raise forms.ValidationError(
                _('Tarih %(min_date)s ile %(max_date)s arasında olmalıdır.'),
                params={
                    'min_date': MIN_REPORT_DATE.isoformat(),
                    'max_date': MAX_REPORT_DATE.isoformat(),
                },
            )
        return value

    def clean_date_from(self):
        return self._validate_date_bounds(self.cleaned_data.get('date_from'))

    def clean_date_to(self):
        return self._validate_date_bounds(self.cleaned_data.get('date_to'))

    def clean(self):
        cleaned_data = super().clean()
        date_from = cleaned_data.get('date_from')
        date_to = cleaned_data.get('date_to')
        if date_from and date_to:
            if date_to < date_from:
                raise forms.ValidationError(
                    _('Bitiş tarihi başlangıç tarihinden önce olamaz.'),
                )
            if 'granularity' not in self.errors:
                granularity = cleaned_data.get('granularity') or 'month'
                if granularity == 'day' and (date_to - date_from).days > MAX_DAILY_RANGE_DAYS:
                    raise forms.ValidationError(
                        _('Günlük görünümde tarih aralığı en fazla %(days)s gün olabilir.'),
                        params={'days': MAX_DAILY_RANGE_DAYS},
                    )
                if granularity == 'week' and date_to > _add_years(date_from, MAX_WEEKLY_RANGE_YEARS):
                    raise forms.ValidationError(
                        _('Haftalık görünümde tarih aralığı en fazla %(years)s yıl olabilir.'),
                        params={'years': MAX_WEEKLY_RANGE_YEARS},
                    )
                if granularity == 'month' and date_to > _add_years(date_from, MAX_MONTHLY_RANGE_YEARS):
                    raise forms.ValidationError(
                        _('Aylık görünümde tarih aralığı en fazla %(years)s yıl olabilir.'),
                        params={'years': MAX_MONTHLY_RANGE_YEARS},
                    )
        return cleaned_data

    def safe_cleaned(self):
        if not self.is_bound:
            return {}
        if self.is_valid():
            return {k: v for k, v in self.cleaned_data.items() if v not in (None, '')}
        return {}

    def apply(self, qs, user):
        if user.role == Role.MANAGER:
            qs = qs.for_department(user.department_id)
        elif user.role != Role.ADMIN:
            qs = qs.none()

        if self.is_bound and not self.is_valid():
            return qs.none()

        data = self.safe_cleaned()
        if data.get('date_from'):
            qs = qs.filter(created_at__date__gte=data['date_from'])
        if data.get('date_to'):
            qs = qs.filter(created_at__date__lte=data['date_to'])
        if data.get('department'):
            qs = qs.filter(department=data['department'])
        if data.get('sender'):
            qs = qs.filter(sender=data['sender'])
        if data.get('assigned_to'):
            qs = qs.filter(assigned_to=data['assigned_to'])
        if data.get('category'):
            qs = qs.filter(category=data['category'])
        if data.get('tag'):
            qs = qs.filter(tags=data['tag'])
        if data.get('priority'):
            qs = qs.filter(priority=data['priority'])
        if data.get('status'):
            qs = qs.filter(status=data['status'])
        return qs.distinct() if data.get('tag') else qs

    def get_granularity(self):
        data = self.safe_cleaned()
        return data.get('granularity') or 'month'

    def as_ticket_query(self, **overrides):
        data = self.safe_cleaned()
        params = {}
        if data.get('date_from'):
            params['date_from'] = data['date_from'].isoformat()
        if data.get('date_to'):
            params['date_to'] = data['date_to'].isoformat()
        if data.get('department'):
            params['department'] = data['department'].pk
        if data.get('sender'):
            params['sender'] = data['sender'].pk
        if data.get('assigned_to'):
            params['assigned_to'] = data['assigned_to'].pk
        if data.get('category'):
            params['category'] = data['category'].pk
        if data.get('tag'):
            params['tag'] = data['tag'].pk
        if data.get('priority'):
            params['priority'] = data['priority']
        if data.get('status'):
            params['status'] = data['status']
        for k, v in overrides.items():
            if v in (None, ''):
                params.pop(k, None)
            else:
                params[k] = v
        return urlencode(params)
