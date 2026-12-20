import os
import re

from django.contrib.auth import authenticate, login, logout, update_session_auth_hash
from django.contrib.auth.forms import PasswordChangeForm
from django.contrib.auth.mixins import LoginRequiredMixin
from django.contrib.auth.decorators import login_required
from django.contrib.auth.password_validation import validate_password
from django.db import transaction
from django.shortcuts import redirect, get_object_or_404
from django.utils.http import url_has_allowed_host_and_scheme
from django.views.decorators.http import require_GET, require_POST
from django.views.generic import TemplateView, FormView, ListView, DetailView, CreateView, UpdateView
from django.urls import reverse_lazy
from django.http import FileResponse, Http404, HttpResponseForbidden
from django.contrib import messages
from django import forms

from django.db.models import Case, IntegerField, Q, When

from .models import User, Role
from .audit import audit_log, AuditCategory
from departments.models import Department
from notifications.models import Notification
from tickets.models import Status, Ticket, TicketHistory, TicketActionType


_RESOLUTION_CONFIRM_ACTIONS = frozenset({
    TicketActionType.RESOLUTION_CONFIRMED,
    TicketActionType.AUTO_CLOSED,
    TicketActionType.CLOSED,
})
_RESOLUTION_FAILURE_ACTIONS = frozenset({
    TicketActionType.RESOLUTION_REJECTED,
    TicketActionType.ESCALATED,
    TicketActionType.REOPENED,
})
_RESOLUTION_RELEVANT_ACTIONS = (
    TicketActionType.RESOLVED,
    TicketActionType.CLOSED,
    TicketActionType.RESOLUTION_CONFIRMED,
    TicketActionType.AUTO_CLOSED,
    TicketActionType.RESOLUTION_REJECTED,
    TicketActionType.ESCALATED,
    TicketActionType.REOPENED,
)


def _build_user_resolution_stats(profile_user):
    candidate_ticket_ids = list(
        TicketHistory.objects
        .filter(
            actor=profile_user,
            action_type__in=(TicketActionType.RESOLVED, TicketActionType.CLOSED),
        )
        .values_list('ticket_id', flat=True)
        .distinct()
    )
    if not candidate_ticket_ids:
        return [], []

    history_rows = (
        TicketHistory.objects
        .filter(
            ticket_id__in=candidate_ticket_ids,
            action_type__in=_RESOLUTION_RELEVANT_ACTIONS,
        )
        .order_by('ticket_id', 'created_at', 'pk')
        .values('ticket_id', 'actor_id', 'action_type', 'created_at')
    )
    events_by_ticket = {}
    for row in history_rows:
        events_by_ticket.setdefault(row['ticket_id'], []).append(row)

    tickets_by_id = (
        Ticket.objects
        .filter(pk__in=candidate_ticket_ids)
        .select_related('category', 'department', 'sender')
        .in_bulk()
    )

    solved_list = []
    for ticket_id, events in events_by_ticket.items():
        ticket = tickets_by_id.get(ticket_id)
        if ticket is None:
            continue

        last_resolved_idx = None
        user_resolved_idx = None
        last_closed_idx = None
        user_closed_idx = None
        for idx, ev in enumerate(events):
            action = ev['action_type']
            if action == TicketActionType.RESOLVED:
                last_resolved_idx = idx
                if ev['actor_id'] == profile_user.pk:
                    user_resolved_idx = idx
            elif action == TicketActionType.CLOSED:
                last_closed_idx = idx
                if ev['actor_id'] == profile_user.pk:
                    user_closed_idx = idx

        if last_resolved_idx is not None:
            user_idx = user_resolved_idx if user_resolved_idx is not None else user_closed_idx
            if user_idx is None:
                continue
            is_last_resolver = user_resolved_idx == last_resolved_idx
            after = events[user_idx + 1:]
            has_failure = any(e['action_type'] in _RESOLUTION_FAILURE_ACTIONS for e in after)
            confirm_events = [e for e in after if e['action_type'] in _RESOLUTION_CONFIRM_ACTIONS]

            if is_last_resolver:
                if has_failure:
                    is_success = False
                    event_time = events[user_idx]['created_at']
                elif confirm_events:
                    is_success = True
                    event_time = confirm_events[-1]['created_at']
                else:
                    # Awaiting requester confirmation; do not mark as failed.
                    continue
            else:
                is_success = False
                event_time = events[user_idx]['created_at']
        else:
            # Legacy tickets that only have CLOSED events keep counting for their actor.
            if user_closed_idx is None:
                continue
            is_last_closer = user_closed_idx == last_closed_idx
            after = events[user_closed_idx + 1:]
            has_failure = any(e['action_type'] in _RESOLUTION_FAILURE_ACTIONS for e in after)
            confirm_events = [e for e in after if e['action_type'] in _RESOLUTION_CONFIRM_ACTIONS]

            if is_last_closer:
                if has_failure or ticket.resolution_confirmed is False:
                    is_success = False
                    event_time = events[user_closed_idx]['created_at']
                elif confirm_events or ticket.status == Status.CLOSED:
                    is_success = True
                    event_time = (
                        confirm_events[-1]['created_at']
                        if confirm_events
                        else events[user_closed_idx]['created_at']
                    )
                else:
                    continue
            else:
                is_success = False
                event_time = events[user_closed_idx]['created_at']

        solved_list.append({
            'ticket': ticket,
            'closed_at': event_time,
            'is_success': is_success,
        })
    solved_list.sort(key=lambda x: x['closed_at'], reverse=True)

    cat_buckets = {}
    NO_CATEGORY = '— Kategorisiz —'
    for entry in solved_list:
        cat = entry['ticket'].category
        key = cat.name if cat else NO_CATEGORY
        bucket = cat_buckets.setdefault(key, {'name': key, 'success': 0, 'failure': 0, 'total': 0})
        if entry['is_success']:
            bucket['success'] += 1
        else:
            bucket['failure'] += 1
        bucket['total'] += 1

    cat_stats = list(cat_buckets.values())
    for s in cat_stats:
        s['success_rate'] = round(s['success'] * 100 / s['total'], 1) if s['total'] else 0.0
    cat_stats.sort(key=lambda x: (-x['total'], x['name']))

    return solved_list, cat_stats


PHONE_DIGIT_COUNT = 11
_MAX_PK = (1 << 63) - 1


def _parse_pk(value):
    if value is None:
        return None
    text = str(value).strip()
    if not text.isascii() or not text.isdigit():
        return None
    pk = int(text)
    if pk <= 0 or pk > _MAX_PK:
        return None
    return pk


def _clean_phone_value(phone):
    phone = (phone or '').strip()
    if not phone:
        return None
    digits = re.sub(r'\D', '', phone)
    if len(digits) != PHONE_DIGIT_COUNT:
        raise forms.ValidationError(
            f'Telefon numarası {PHONE_DIGIT_COUNT} haneli olmalıdır (ör. 05XX XXX XX XX).'
        )
    if not digits.startswith('0'):
        raise forms.ValidationError('Telefon numarası "0" ile başlamalıdır.')
    return digits


def _active_admin_pks_for_update():
    # Evaluate without .count(): PostgreSQL forbids FOR UPDATE with aggregates.
    return set(
        User.objects
        .select_for_update(of=('self',))
        .filter(role=Role.ADMIN, is_active=True)
        .order_by('pk')
        .values_list('pk', flat=True)
    )

# Kullanıcı giriş formu
class LoginForm(forms.Form):
    username = forms.CharField(
        label='Kullanıcı Adı',
        max_length=150,
        widget=forms.TextInput(attrs={
            'class': 'form-control',
            'placeholder': 'Kullanıcı adınızı girin',
        }),
    )
    password = forms.CharField(
        label='Şifre',
        widget=forms.PasswordInput(attrs={
            'class': 'form-control',
            'placeholder': 'Şifrenizi girin',
        }),
    )

# Kullanıcı giriş görünümü
class LoginView(FormView):
    template_name = 'identity/login.html'
    form_class = LoginForm
    success_url = reverse_lazy('home')

    def form_valid(self, form):
        username = form.cleaned_data['username']
        password = form.cleaned_data['password']
        user = authenticate(self.request, username=username, password=password)

        if user is not None:
            login(self.request, user)
            audit_log(self.request, AuditCategory.AUTH, 'Giriş başarılı', actor=user, target=user)
            messages.success(self.request, f'Hoş geldiniz, {user.get_full_name() or user.username}!')
            next_url = self.request.POST.get('next') or self.request.GET.get('next', '')
            if not url_has_allowed_host_and_scheme(
                next_url,
                allowed_hosts={self.request.get_host()},
                require_https=self.request.is_secure(),
            ):
                next_url = self.get_success_url()
            return redirect(next_url)
        else:
            try:
                existing = User.objects.get(username=username)
            except User.DoesNotExist:
                # Match the extra hash on known users to avoid timing differences.
                User().set_password(password)
                audit_log(self.request, AuditCategory.AUTH,
                          'Başarısız giriş denemesi (bilinmeyen kullanıcı)',
                          actor=None)
            else:
                password_matches = existing.check_password(password)
                audit_log(self.request, AuditCategory.AUTH,
                          f'Başarısız giriş denemesi (kullanıcı: {existing.username})',
                          actor=None, target=existing)
                if not existing.is_active and password_matches:
                    messages.warning(
                        self.request,
                        'Hesabınız henüz admin tarafından onaylanmamıştır. '
                        'Lütfen onay sürecini bekleyin.',
                    )
                    return self.form_invalid(form)
            messages.error(self.request, 'Geçersiz kullanıcı adı veya şifre.')
            return self.form_invalid(form)

    def dispatch(self, request, *args, **kwargs):
        if request.user.is_authenticated:
            return redirect(self.success_url)
        return super().dispatch(request, *args, **kwargs)


# Kullanıcı çıkış işlemi
@require_POST
def logout_view(request):
    actor = request.user if request.user.is_authenticated else None
    if actor:
        audit_log(request, AuditCategory.AUTH, 'Çıkış yapıldı', actor=actor, target=actor)
    logout(request)
    messages.info(request, 'Başarıyla çıkış yapıldı.')
    return redirect('identity:login')


REGISTER_ROLE_CHOICES = [
    (r.value, r.label) for r in Role if r != Role.ADMIN
]


# Kayıt formu — kullanıcı opsiyonel rol/departman talep eder, admin onayında değiştirebilir.
class RegisterForm(forms.ModelForm):
    password = forms.CharField(
        label='Şifre',
        widget=forms.PasswordInput(attrs={
            'class': 'form-control',
            'placeholder': 'Şifre belirleyin',
        }),
    )
    password_confirm = forms.CharField(
        label='Şifre Tekrar',
        widget=forms.PasswordInput(attrs={
            'class': 'form-control',
            'placeholder': 'Şifrenizi tekrar girin',
        }),
    )
    role = forms.ChoiceField(
        label='Rol',
        required=False,
        choices=[('', '— Seçilmedi —')] + REGISTER_ROLE_CHOICES,
        widget=forms.Select(attrs={'class': 'form-select'}),
    )
    department = forms.ModelChoiceField(
        label='Departman',
        required=False,
        queryset=None,
        empty_label='— Seçilmedi —',
        widget=forms.Select(attrs={'class': 'form-select'}),
    )

    class Meta:
        model = User
        fields = ['username', 'first_name', 'last_name', 'email', 'phone',
                  'department']

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields['department'].queryset = Department.objects.order_by('name')

    def clean_username(self):
        username = self.cleaned_data.get('username', '').strip()
        if User.objects.filter(username__iexact=username).exists():
            raise forms.ValidationError('Bu kullanıcı adı zaten kullanılıyor.')
        return username

    def clean_phone(self):
        return _clean_phone_value(self.cleaned_data.get('phone'))

    def clean_password_confirm(self):
        password = self.cleaned_data.get('password')
        password_confirm = self.cleaned_data.get('password_confirm')
        if password and password_confirm and password != password_confirm:
            raise forms.ValidationError('Şifreler eşleşmiyor.')
        return password_confirm

    def clean_role(self):
        role = self.cleaned_data.get('role') or ''
        if role == Role.ADMIN:
            raise forms.ValidationError('Admin rolü kayıt sırasında seçilemez.')
        return role

    def _post_clean(self):
        super()._post_clean()
        password = self.cleaned_data.get('password')
        if password:
            try:
                validate_password(password, self.instance)
            except forms.ValidationError as error:
                self.add_error('password', error)

    def save(self, commit=True):
        user = super().save(commit=False)
        user.set_password(self.cleaned_data['password'])
        user.role = Role.EMPLOYEE
        user.is_active = False
        if commit:
            user.save()
        return user

# Kayıt view'ı — anonim kullanıcılar için
class RegisterView(FormView):
    template_name = 'identity/register.html'
    form_class = RegisterForm
    success_url = reverse_lazy('identity:login')

    def form_valid(self, form):
        requested_role = form.cleaned_data.get('role') or Role.EMPLOYEE
        requested_role_label = Role(requested_role).label
        with transaction.atomic():
            new_user = form.save()
            request_summary = f'istenen rol: {requested_role_label}'
            if new_user.department:
                request_summary += f', departman: {new_user.department.name}'
            audit_log(self.request, AuditCategory.USER,
                      f'Yeni kullanıcı kaydı (onay bekliyor): {new_user.username} ({request_summary})',
                      actor=None, target=new_user)
            admins = User.objects.filter(role=Role.ADMIN, is_active=True)
            full_name = new_user.get_full_name() or new_user.username
            Notification.objects.bulk_create([
                Notification(
                    recipient=admin,
                    ticket=None,
                    message=(
                        f'Yeni kullanıcı kaydı: "{full_name}" (@{new_user.username}), '
                        f'{request_summary}. Onayınızı bekliyor.'
                    ),
                )
                for admin in admins
            ])
        messages.success(
            self.request,
            'Kayıt başarılı! Hesabınız admin onayına gönderildi. '
            'Onaylandıktan sonra giriş yapabilirsiniz.',
        )
        return super().form_valid(form)

    def dispatch(self, request, *args, **kwargs):
        if request.user.is_authenticated:
            return redirect('home')
        return super().dispatch(request, *args, **kwargs)


_AVATAR_CONTENT_TYPES = {
    '.png': 'image/png',
    '.jpg': 'image/jpeg',
    '.jpeg': 'image/jpeg',
    '.webp': 'image/webp',
}
_AVATAR_CACHE_MAX_AGE = 300


# Kullanıcı profil görünümü
class ProfileView(LoginRequiredMixin, TemplateView):
    template_name = 'identity/profile.html'


@login_required
@require_GET
def user_avatar_view(request, pk):
    target_user = get_object_or_404(User, pk=pk)
    if not target_user.avatar:
        raise Http404
    ext = os.path.splitext(target_user.avatar.name)[1].lower()
    content_type = _AVATAR_CONTENT_TYPES.get(ext)
    if content_type is None:
        # Reject legacy uploads with non-raster extensions instead of serving them inline.
        raise Http404
    try:
        file_handle = target_user.avatar.open('rb')
    except FileNotFoundError:
        raise Http404
    response = FileResponse(file_handle, as_attachment=False, content_type=content_type)
    response['X-Content-Type-Options'] = 'nosniff'
    response['Cache-Control'] = f'private, max-age={_AVATAR_CACHE_MAX_AGE}'
    return response


class ProfileForm(forms.ModelForm):
    class Meta:
        model = User
        fields = ['first_name', 'last_name', 'email', 'phone', 'avatar']
        widgets = {
            'avatar': forms.FileInput,
        }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        # Skip stored avatar validation and writes unless a new file was uploaded.
        if self.is_bound and self.add_prefix('avatar') not in self.files:
            self.fields.pop('avatar', None)

    def clean_phone(self):
        return _clean_phone_value(self.cleaned_data.get('phone'))

    def save(self, commit=True):
        user = super().save(commit=False)
        if commit:
            update_fields = list(self.fields) if user.pk is not None else None
            user.save(update_fields=update_fields)
        return user


# Kullanıcı bilgilerini güncelleme
@login_required
def profile_update_view(request):
    if request.method != 'POST':
        return redirect('identity:profile')

    # Bind to a fresh row so failed validation cannot mutate request.user in memory.
    user_instance = User.objects.get(pk=request.user.pk)
    form = ProfileForm(request.POST, request.FILES, instance=user_instance)
    if not form.is_valid():
        for errors in form.errors.values():
            for error in errors:
                messages.error(request, f'{error}')
        return redirect('identity:profile')

    with transaction.atomic():
        user = form.save()
        audit_log(request, AuditCategory.USER, 'Profil bilgileri güncellendi', target=user)
    messages.success(request, 'Profil bilgileriniz başarıyla güncellendi.')
    return redirect('identity:profile')


# Kullanıcı kendi şifresini değiştirir
@login_required
def password_change_view(request):
    if request.method != 'POST':
        return redirect('identity:profile')

    form = PasswordChangeForm(user=request.user, data=request.POST)
    if form.is_valid():
        with transaction.atomic():
            user = form.save()
            audit_log(request, AuditCategory.AUTH, 'Şifre değiştirildi', target=user)
        update_session_auth_hash(request, user)
        messages.success(request, 'Şifreniz başarıyla değiştirildi.')
    else:
        for field, errors in form.errors.items():
            for error in errors:
                messages.error(request, f'{error}')

    return redirect('identity:profile')


# Kullanıcı kendi hesabını siler (deaktif eder ve çıkış yapar)
@login_required
@require_POST
def profile_delete_view(request):
    username = request.user.username

    with transaction.atomic():
        active_admin_pks = _active_admin_pks_for_update()
        user = User.objects.select_for_update(of=('self',)).get(pk=request.user.pk)
        if user.pk in active_admin_pks and len(active_admin_pks) <= 1:
            messages.error(request, 'Sistemdeki son aktif admin hesabı silinemez veya deaktif edilemez.')
            return redirect('identity:profile')

        user.is_active = False
        user.save(update_fields=['is_active'])
        audit_log(request, AuditCategory.USER, 'Kullanıcı kendi hesabını deaktif etti',
                  actor=user, target=user)

    logout(request)
    messages.info(request, f'"{username}" hesabınız başarıyla silindi.')
    return redirect('identity:login')

# Yetki kontrolü mixin — Sadece ADMIN rolü erişebilir
class AdminRequiredMixin(LoginRequiredMixin):
    def dispatch(self, request, *args, **kwargs):
        if not request.user.is_authenticated:
            return self.handle_no_permission()
        if request.user.role != Role.ADMIN:
            return HttpResponseForbidden('Bu sayfaya erişim yetkiniz bulunmamaktadır.')
        return super().dispatch(request, *args, **kwargs)


# MANAGER veya ADMIN rolündeki kullanıcılar erişebilir
class ManagerOrAdminRequiredMixin(LoginRequiredMixin):
    def dispatch(self, request, *args, **kwargs):
        if not request.user.is_authenticated:
            return self.handle_no_permission()
        if request.user.role not in (Role.MANAGER, Role.ADMIN):
            return HttpResponseForbidden('Bu sayfaya erişim yetkiniz bulunmamaktadır.')
        return super().dispatch(request, *args, **kwargs)

# Kullanıcı listesi — Sadece ADMIN
class UserListView(AdminRequiredMixin, ListView):
    model = User
    template_name = 'identity/user_list.html'
    context_object_name = 'users'
    paginate_by = 25

    def get_queryset(self):
        qs = User.objects.select_related('department')

        q = self.request.GET.get('q', '').strip()
        if q:
            qs = qs.filter(
                Q(username__icontains=q)
                | Q(first_name__icontains=q)
                | Q(last_name__icontains=q)
                | Q(email__icontains=q)
            )

        role_filter = self.request.GET.get('role')
        if role_filter and role_filter in dict(Role.choices):
            qs = qs.filter(role=role_filter)

        department_filter = self.request.GET.get('department')
        dept_pk = _parse_pk(department_filter)
        if dept_pk is not None:
            qs = qs.filter(department_id=dept_pk)
        elif department_filter == 'none':
            qs = qs.filter(department__isnull=True)

        status_filter = self.request.GET.get('status')
        if status_filter == 'active':
            qs = qs.filter(is_active=True)
        elif status_filter == 'inactive':
            qs = qs.filter(is_active=False)

        sort = self.request.GET.get('sort', 'username')
        if sort in ('role', '-role'):
            role_order = Case(
                When(role=Role.ADMIN, then=0),
                When(role=Role.MANAGER, then=1),
                When(role=Role.AGENT, then=2),
                When(role=Role.EMPLOYEE, then=3),
                default=4,
                output_field=IntegerField(),
            )
            qs = qs.annotate(role_order=role_order)
            if sort == 'role':
                return qs.order_by('role_order', 'username')
            return qs.order_by('-role_order', 'username')

        allowed_sorts = {
            'username': 'username',
            '-username': '-username',
            'role': 'role',
            '-role': '-role',
            'department': 'department__name',
            '-department': '-department__name',
            'name': 'first_name',
            '-name': '-first_name',
        }
        qs = qs.order_by(allowed_sorts.get(sort, 'username'))
        return qs

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context['pending_count'] = User.objects.filter(
            is_active=False, last_login__isnull=True,
        ).count()

        context['role_choices'] = Role.choices
        context['departments'] = Department.objects.order_by('name')

        context['current_q'] = self.request.GET.get('q', '')
        context['current_role'] = self.request.GET.get('role', '')
        context['current_department'] = self.request.GET.get('department', '')
        context['current_status'] = self.request.GET.get('status', '')
        context['current_sort'] = self.request.GET.get('sort', 'username')
        return context

# Kullanıcı detay — Sadece ADMIN
class UserDetailView(AdminRequiredMixin, DetailView):
    model = User
    template_name = 'identity/user_detail.html'
    context_object_name = 'profile_user'

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        profile_user = self.object
        context['sent_tickets_count'] = profile_user.sent_tickets.count()
        context['activity'] = (
            TicketHistory.objects
            .filter(actor=profile_user)
            .select_related('ticket')
            .order_by('-created_at')[:30]
        )

        if profile_user.role in (Role.AGENT, Role.MANAGER, Role.ADMIN):
            solved, cat_stats = _build_user_resolution_stats(profile_user)
            context['solved_tickets'] = solved
            context['category_stats'] = cat_stats
            context['solved_success_count'] = sum(1 for s in solved if s['is_success'])
            context['solved_failure_count'] = sum(1 for s in solved if not s['is_success'])
            context['solved_total_count'] = len(solved)
            if context['solved_total_count']:
                context['solved_success_rate'] = round(
                    context['solved_success_count'] * 100 / context['solved_total_count'], 1
                )
            else:
                context['solved_success_rate'] = 0.0
        return context

# Kullanıcı oluşturma formu (Admin tarafından)
class UserCreateForm(forms.ModelForm):
    password = forms.CharField(
        label='Şifre',
        widget=forms.PasswordInput(attrs={
            'class': 'form-control',
            'placeholder': 'Şifre belirleyin',
        }),
    )

    class Meta:
        model = User
        fields = ['username', 'first_name', 'last_name', 'email', 'phone', 'role', 'department']

    def _post_clean(self):
        super()._post_clean()
        password = self.cleaned_data.get('password')
        if password:
            try:
                validate_password(password, self.instance)
            except forms.ValidationError as error:
                self.add_error('password', error)

    def save(self, commit=True):
        user = super().save(commit=False)
        user.set_password(self.cleaned_data['password'])
        if commit:
            user.save()
        return user

# Yeni kullanıcı oluşturma — Sadece ADMIN
class UserCreateView(AdminRequiredMixin, CreateView):
    model = User
    form_class = UserCreateForm
    template_name = 'identity/user_form.html'
    success_url = reverse_lazy('identity:user_list')

    def form_valid(self, form):
        with transaction.atomic():
            response = super().form_valid(form)
            audit_log(self.request, AuditCategory.USER,
                      f'Yeni kullanıcı oluşturuldu: {self.object.username}',
                      target=self.object)
        messages.success(self.request, f'"{self.object.username}" kullanıcısı başarıyla oluşturuldu.')
        return response

# Kullanıcı güncelleme formu (şifresiz)
class UserUpdateForm(forms.ModelForm):
    class Meta:
        model = User
        fields = ['username', 'first_name', 'last_name', 'email', 'phone', 'role', 'department', 'is_active']

# Kullanıcı güncelleme — Sadece ADMIN
class UserUpdateView(AdminRequiredMixin, UpdateView):
    model = User
    form_class = UserUpdateForm
    template_name = 'identity/user_form.html'
    context_object_name = 'profile_user'

    def get_success_url(self):
        return reverse_lazy('identity:user_detail', kwargs={'pk': self.object.pk})

    def form_valid(self, form):
        with transaction.atomic():
            active_admin_pks = _active_admin_pks_for_update()
            locked_user = User.objects.select_for_update(of=('self',)).get(pk=self.object.pk)
            was_active_admin = locked_user.pk in active_admin_pks
            will_be_active_admin = (
                form.cleaned_data['is_active']
                and (form.cleaned_data['role'] == Role.ADMIN or locked_user.is_superuser)
            )
            if was_active_admin and not will_be_active_admin and len(active_admin_pks) <= 1:
                if not form.cleaned_data['is_active']:
                    form.add_error('is_active', 'Sistemdeki son aktif admin hesabı deaktif edilemez.')
                if form.cleaned_data['role'] != Role.ADMIN and not locked_user.is_superuser:
                    form.add_error('role', 'Sistemdeki son aktif adminin rolü değiştirilemez.')
                return self.form_invalid(form)

            response = super().form_valid(form)
            audit_log(self.request, AuditCategory.USER,
                      f'Kullanıcı güncellendi: {self.object.username}',
                      target=self.object)
        messages.success(self.request, f'"{self.object.username}" kullanıcısı başarıyla güncellendi.')
        return response

# Kullanıcı silme (ADMIN): hesap kalıcı silinir; ilişkili kayıtlar FK SET_NULL ile kalır.
@login_required
@require_POST
def user_delete_view(request, pk):
    if request.user.role != Role.ADMIN:
        return HttpResponseForbidden('Bu işlem için yetkiniz bulunmamaktadır.')

    with transaction.atomic():
        active_admin_pks = _active_admin_pks_for_update()
        user = get_object_or_404(User.objects.select_for_update(of=('self',)), pk=pk)

        if user == request.user:
            messages.warning(request, 'Kendi hesabınızı silemezsiniz.')
            return redirect('identity:user_detail', pk=pk)

        if user.pk in active_admin_pks and len(active_admin_pks) <= 1:
            messages.error(request, 'Sistemdeki son aktif admin hesabı silinemez.')
            return redirect('identity:user_detail', pk=pk)

        username = user.username
        user.delete()
        audit_log(request, AuditCategory.USER, f'Kullanıcı kalıcı silindi: {username}',
                  target=username)

    messages.success(request, f'"{username}" kullanıcısı kalıcı olarak silindi.')
    return redirect('identity:user_list')

# Kullanıcıyı deaktif et / aktif et — Sadece ADMIN. Silme değil; sadece is_active toggle.
@login_required
@require_POST
def user_deactivate_view(request, pk):
    if request.user.role != Role.ADMIN:
        return HttpResponseForbidden('Bu işlem için yetkiniz bulunmamaktadır.')

    with transaction.atomic():
        active_admin_pks = _active_admin_pks_for_update()
        user = get_object_or_404(User.objects.select_for_update(of=('self',)), pk=pk)
        if user == request.user:
            messages.warning(request, 'Kendi hesabınızı deaktif edemezsiniz.')
            return redirect('identity:user_detail', pk=pk)

        if user.is_active:
            if user.pk in active_admin_pks and len(active_admin_pks) <= 1:
                messages.error(request, 'Sistemdeki son aktif admin hesabı deaktif edilemez.')
                return redirect('identity:user_detail', pk=pk)
            user.is_active = False
            user.save(update_fields=['is_active'])
            audit_log(request, AuditCategory.USER,
                      f'Kullanıcı deaktif edildi: {user.username}', target=user)
            messages.success(request, f'"{user.username}" hesabı deaktif edildi.')
        else:
            user.is_active = True
            user.save(update_fields=['is_active'])
            audit_log(request, AuditCategory.USER,
                      f'Kullanıcı yeniden aktif edildi: {user.username}', target=user)
            messages.success(request, f'"{user.username}" hesabı yeniden aktif edildi.')
    return redirect('identity:user_detail', pk=pk)


# Toplu kullanıcı işlemi — Sadece ADMIN
@login_required
@require_POST
def user_bulk_action_view(request):
    if request.user.role != Role.ADMIN:
        return HttpResponseForbidden('Bu işlem için yetkiniz bulunmamaktadır.')
    action = request.POST.get('action', '')
    raw_user_ids = request.POST.getlist('user_ids')
    if not raw_user_ids:
        messages.warning(request, 'Lütfen en az bir kullanıcı seçin.')
        return redirect('identity:user_list')

    user_ids = []
    for raw_id in raw_user_ids:
        parsed = _parse_pk(raw_id)
        if parsed is None:
            messages.error(request, 'Geçersiz kullanıcı seçimi.')
            return redirect('identity:user_list')
        user_ids.append(parsed)

    qs = User.objects.filter(pk__in=user_ids).exclude(pk=request.user.pk)

    if action == 'approve':
        with transaction.atomic():
            inactive_qs = qs.filter(is_active=False)
            skipped_count = inactive_qs.filter(last_login__isnull=False).count()
            count = inactive_qs.filter(last_login__isnull=True).update(is_active=True)
            if count:
                audit_log(request, AuditCategory.USER, f'Toplu onay: {count} kullanıcı aktif edildi')
        if count:
            messages.success(request, f'{count} kullanıcı onaylandı ve aktif edildi.')
        if skipped_count:
            messages.warning(
                request,
                f'Daha önce giriş yapmış {skipped_count} deaktif hesap atlandı; '
                'detay sayfalarından yeniden aktif edebilirsiniz.',
            )
        if not count and not skipped_count:
            messages.info(request, 'Onaylanacak pasif kullanıcı bulunamadı.')
    elif action == 'deactivate':
        with transaction.atomic():
            active_admin_pks = _active_admin_pks_for_update()
            target_pks = set(
                qs.select_for_update(of=('self',))
                .filter(is_active=True)
                .order_by('pk')
                .values_list('pk', flat=True)
            )
            if active_admin_pks and not (active_admin_pks - target_pks):
                messages.error(request, 'Sistemdeki son aktif admin hesabı deaktif edilemez.')
                return redirect('identity:user_list')
            count = User.objects.filter(pk__in=target_pks).update(is_active=False)
            if count:
                audit_log(request, AuditCategory.USER, f'Toplu deaktif: {count} kullanıcı pasifleştirildi')
        messages.success(request, f'{count} kullanıcı deaktif edildi.')
    else:
        messages.error(request, 'Geçersiz işlem.')

    return redirect('identity:user_list')


# Kullanıcı onaylama — Sadece ADMIN (pasif hesabı aktif yapar)
@login_required
@require_POST
def user_approve_view(request, pk):
    if request.user.role != Role.ADMIN:
        return HttpResponseForbidden('Bu işlem için yetkiniz bulunmamaktadır.')

    with transaction.atomic():
        user = get_object_or_404(User.objects.select_for_update(of=('self',)), pk=pk)
        user.is_active = True
        user.save(update_fields=['is_active'])
        audit_log(request, AuditCategory.USER,
                  f'Kullanıcı onaylandı: {user.username}', target=user)

    messages.success(request, f'"{user.username}" kullanıcısı onaylandı ve aktif edildi.')
    return redirect('identity:user_list')
