import os
import re
import uuid

from django.contrib.auth import authenticate, login, logout, update_session_auth_hash
from django.contrib.auth.forms import PasswordChangeForm, SetPasswordForm
from django.contrib.auth.mixins import LoginRequiredMixin
from django.contrib.auth.decorators import login_required
from django.contrib.auth.password_validation import validate_password
from django.db import connection, transaction
from django.shortcuts import redirect, get_object_or_404
from django.utils.http import url_has_allowed_host_and_scheme
from django.utils.translation import gettext as _
from django.views.decorators.http import require_GET, require_POST
from django.views.generic import TemplateView, FormView, ListView, DetailView, CreateView, UpdateView
from django.urls import reverse_lazy
from django.http import FileResponse, Http404, HttpResponseForbidden
from django.contrib import messages
from django import forms

from django.db.models import Case, IntegerField, Q, When

from . import permissions
from .audit import audit_log, AuditCategory
from .locking import lock_active_admins_and_target, lock_username
from .models import User, Role
from .password_attempts import (
    PASSWORD_CHANGE_FAILED_ACTION,
    PROFILE_DELETE_FAILED_ACTION,
    password_attempt_limit_reached,
    record_failed_password_attempt,
)
from .registration import register_pending_user
from .validators import normalize_phone, parse_pk
from departments.models import Department
from tickets.assignments import release_assigned_tickets
from tickets.resolutions import user_resolution_stats


def _clean_unique_username(username, exclude_pk=None):
    username = User.normalize_username((username or '').strip())
    if connection.vendor == 'sqlite':
        # SQLite's built-in case-insensitive LIKE only folds ASCII.
        qs = User.objects.filter(username__iregex=rf'^{re.escape(username)}$')
    else:
        qs = User.objects.filter(username__iexact=username)
    if exclude_pk is not None:
        qs = qs.exclude(pk=exclude_pk)
    if qs.exists():
        raise forms.ValidationError(_('Bu kullanıcı adı zaten kullanılıyor.'))
    return username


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
        return _clean_unique_username(self.cleaned_data.get('username'))

    def clean_phone(self):
        return normalize_phone(self.cleaned_data.get('phone'))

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

    @transaction.atomic
    def post(self, request, *args, **kwargs):
        lock_username(request.POST.get('username', ''))
        return super().post(request, *args, **kwargs)

    def form_valid(self, form):
        if register_pending_user(self.request, form) is None:
            form.add_error(
                None,
                _('Çok fazla kayıt işlemi yapıldı. Lütfen bir saat sonra tekrar deneyin.'),
            )
            return self.render_to_response(self.get_context_data(form=form), status=429)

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
        return normalize_phone(self.cleaned_data.get('phone'))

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

    with transaction.atomic():
        # Bind to a fresh locked row so failed validation cannot mutate request.user in memory.
        user_instance = User.objects.select_for_update(of=('self',)).get(pk=request.user.pk)
        form = ProfileForm(request.POST, request.FILES, instance=user_instance)
        if not form.is_valid():
            for errors in form.errors.values():
                for error in errors:
                    messages.error(request, f'{error}')
            return redirect('identity:profile')

        user = form.save()
        audit_log(request, AuditCategory.USER, 'Profil bilgileri güncellendi', target=user)
    messages.success(request, 'Profil bilgileriniz başarıyla güncellendi.')
    return redirect('identity:profile')


# Kullanıcı kendi şifresini değiştirir
@login_required
def password_change_view(request):
    if request.method != 'POST':
        return redirect('identity:profile')

    with transaction.atomic():
        user = get_object_or_404(User.objects.select_for_update(of=('self',)), pk=request.user.pk, is_active=True)
        if password_attempt_limit_reached(request, user):
            messages.error(
                request,
                _('Çok fazla hatalı şifre denemesi. Lütfen 15 dakika sonra tekrar deneyin.'),
            )
            return redirect('identity:profile')
        form = PasswordChangeForm(user=user, data=request.POST)
        if form.is_valid():
            form.save(commit=False)
            user.save(update_fields=['password'])
            audit_log(request, AuditCategory.AUTH, 'Şifre değiştirildi', target=user)
        elif form.has_error('old_password', 'password_incorrect'):
            record_failed_password_attempt(request, user, PASSWORD_CHANGE_FAILED_ACTION)
    if not form.errors:
        update_session_auth_hash(request, user)
        messages.success(request, 'Şifreniz başarıyla değiştirildi.')
    else:
        for field, errors in form.errors.items():
            for error in errors:
                messages.error(request, f'{error}')

    return redirect('identity:profile')


# Kullanıcı kendi hesabını deaktif eder ve çıkış yapar
@login_required
@require_POST
def profile_delete_view(request):
    password = request.POST.get('password', '')
    username = request.user.username

    with transaction.atomic():
        active_admin_pks = lock_active_admins_and_target(request.user.pk)
        user = User.objects.select_for_update(of=('self',), no_key=True).get(pk=request.user.pk)
        if password_attempt_limit_reached(request, user):
            messages.error(
                request,
                _('Çok fazla hatalı şifre denemesi. Lütfen 15 dakika sonra tekrar deneyin.'),
            )
            return redirect('identity:profile')
        if not password:
            messages.error(request, _('Mevcut şifreniz hatalı.'))
            return redirect('identity:profile')
        if not user.check_password(password):
            record_failed_password_attempt(request, user, PROFILE_DELETE_FAILED_ACTION)
            messages.error(request, _('Mevcut şifreniz hatalı.'))
            return redirect('identity:profile')
        if user.pk in active_admin_pks and len(active_admin_pks) <= 1:
            messages.error(request, _('Sistemdeki son aktif admin hesabı deaktif edilemez.'))
            return redirect('identity:profile')

        user.is_active = False
        user.save(update_fields=['is_active'])
        release_assigned_tickets(
            [user],
            actor=user,
            reason='Atanan personel hesabını deaktif ettiği için atama kaldırıldı.',
            request=request,
        )
        audit_log(request, AuditCategory.USER, 'Kullanıcı kendi hesabını deaktif etti',
                  actor=user, target=user)

    logout(request)
    messages.info(request, _('"%(username)s" hesabınız deaktif edildi.') % {'username': username})
    return redirect('identity:login')

# Kullanıcı listesi — Sadece ADMIN
class UserListView(permissions.AdminRequiredMixin, ListView):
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
        dept_pk = parse_pk(department_filter)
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
class UserDetailView(permissions.AdminRequiredMixin, DetailView):
    model = User
    template_name = 'identity/user_detail.html'
    context_object_name = 'profile_user'

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        profile_user = self.object
        context['sent_tickets_count'] = profile_user.sent_tickets.count()
        context['activity'] = (
            profile_user.ticket_actions
            .select_related('ticket')
            .order_by('-created_at')[:30]
        )

        if profile_user.role in (Role.AGENT, Role.MANAGER, Role.ADMIN):
            solved, cat_stats = user_resolution_stats(profile_user)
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

    def clean_username(self):
        return _clean_unique_username(self.cleaned_data.get('username'))

    def clean_phone(self):
        return normalize_phone(self.cleaned_data.get('phone'))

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
class UserCreateView(permissions.AdminRequiredMixin, CreateView):
    model = User
    form_class = UserCreateForm
    template_name = 'identity/user_form.html'
    success_url = reverse_lazy('identity:user_list')

    @transaction.atomic
    def post(self, request, *args, **kwargs):
        lock_username(request.POST.get('username', ''))
        if not User.objects.select_for_update(of=('self',)).filter(
            pk=request.user.pk, role=Role.ADMIN, is_active=True,
        ).exists():
            return HttpResponseForbidden(_('Bu işlem için yetkiniz bulunmamaktadır.'))
        return super().post(request, *args, **kwargs)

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

    def clean_username(self):
        return _clean_unique_username(
            self.cleaned_data.get('username'),
            exclude_pk=self.instance.pk,
        )

    def clean_phone(self):
        return normalize_phone(self.cleaned_data.get('phone'))

    def save(self, commit=True):
        user = super().save(commit=False)
        if commit:
            update_fields = list(self.fields) if user.pk is not None else None
            user.save(update_fields=update_fields)
        return user


# Kullanıcı güncelleme — Sadece ADMIN
class UserUpdateView(permissions.AdminRequiredMixin, UpdateView):
    model = User
    form_class = UserUpdateForm
    template_name = 'identity/user_form.html'
    context_object_name = 'profile_user'

    def get_queryset(self):
        if self.request.method == 'POST':
            return User.objects.select_for_update(of=('self',), no_key=True)
        return User.objects.all()

    def get_success_url(self):
        return reverse_lazy('identity:user_detail', kwargs={'pk': self.object.pk})

    def post(self, request, *args, **kwargs):
        with transaction.atomic():
            lock_username(request.POST.get('username', ''))
            self._active_admin_pks = lock_active_admins_and_target(kwargs['pk'])
            if request.user.pk not in self._active_admin_pks:
                return HttpResponseForbidden(_('Bu işlem için yetkiniz bulunmamaktadır.'))
            self.object = self.get_object()
            self._old_role = self.object.role
            self._old_is_active = self.object.is_active
            form = self.get_form()
            if form.is_valid():
                return self.form_valid(form)
            self.object.role = self._old_role
            self.object.is_active = self._old_is_active
            return self.form_invalid(form)

    def form_valid(self, form):
        if (
            self.request.POST.get('original_role', self._old_role) != self._old_role
            or self.request.POST.get('original_active', str(int(self._old_is_active))) != str(int(self._old_is_active))
        ):
            form.add_error('role', _('Hesap değişti. Sayfayı yenileyip tekrar deneyin.'))
            self.object.role = self._old_role
            self.object.is_active = self._old_is_active
            return self.form_invalid(form)
        was_active_admin = self.object.pk in self._active_admin_pks
        will_be_active_admin = (
            form.cleaned_data['is_active']
            and (form.cleaned_data['role'] == Role.ADMIN or self.object.is_superuser)
        )
        if was_active_admin and not will_be_active_admin and len(self._active_admin_pks) <= 1:
            if not form.cleaned_data['is_active']:
                form.add_error('is_active', 'Sistemdeki son aktif admin hesabı deaktif edilemez.')
            if form.cleaned_data['role'] != Role.ADMIN and not self.object.is_superuser:
                form.add_error('role', 'Sistemdeki son aktif adminin rolü değiştirilemez.')
            self.object.role = self._old_role
            self.object.is_active = self._old_is_active
            return self.form_invalid(form)

        response = super().form_valid(form)
        deactivated = self._old_is_active and not self.object.is_active
        demoted_to_employee = (
            self._old_role != Role.EMPLOYEE and self.object.role == Role.EMPLOYEE
        )
        if deactivated or demoted_to_employee:
            reason = (
                'Atanan personel deaktif edildiği için atama kaldırıldı.'
                if deactivated
                else 'Atanan personelin rolü değiştirildiği için atama kaldırıldı.'
            )
            release_assigned_tickets(
                [self.object],
                actor=self.request.user,
                reason=reason,
                request=self.request,
            )
        changes = []
        if self._old_role != self.object.role:
            old_role_label = dict(Role.choices).get(self._old_role, self._old_role)
            new_role_label = dict(Role.choices).get(self.object.role, self.object.role)
            changes.append(
                f'rol: {old_role_label} [{self._old_role}] -> {new_role_label} [{self.object.role}]'
            )
        if self._old_is_active != self.object.is_active:
            old_state = 'aktif' if self._old_is_active else 'pasif'
            new_state = 'aktif' if self.object.is_active else 'pasif'
            changes.append(
                f'durum: {old_state} [is_active={self._old_is_active}] -> '
                f'{new_state} [is_active={self.object.is_active}]'
            )
        action_msg = f'Kullanıcı güncellendi: {self.object.username}'
        if changes:
            action_msg += f' ({", ".join(changes)})'
        audit_log(self.request, AuditCategory.USER, action_msg, target=self.object)
        messages.success(self.request, f'"{self.object.username}" kullanıcısı başarıyla güncellendi.')
        return response


class UserPasswordResetView(permissions.AdminRequiredMixin, FormView):
    template_name = 'identity/user_password_reset.html'
    form_class = SetPasswordForm

    def get(self, request, *args, **kwargs):
        self.target_user = get_object_or_404(User, pk=kwargs['pk'])
        if self.target_user.pk == request.user.pk:
            return redirect('identity:profile')
        return super().get(request, *args, **kwargs)

    @transaction.atomic
    def post(self, request, *args, **kwargs):
        if kwargs['pk'] == request.user.pk:
            return redirect('identity:profile')
        users = {
            user.pk: user for user in User.objects.select_for_update(of=('self',))
            .filter(pk__in=[request.user.pk, kwargs['pk']]).order_by('pk')
        }
        admin = users.get(request.user.pk)
        if not admin or not admin.is_active or not admin.is_admin or admin.password != request.user.password:
            return HttpResponseForbidden(_('Bu işlem için yetkiniz bulunmamaktadır.'))
        self.target_user = users.get(kwargs['pk'])
        if not self.target_user:
            raise Http404
        return super().post(request, *args, **kwargs)

    def get_form_kwargs(self):
        kwargs = super().get_form_kwargs()
        kwargs['user'] = self.target_user
        return kwargs

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context['profile_user'] = self.target_user
        return context

    def form_valid(self, form):
        locked_user = form.save(commit=False)
        locked_user.save(update_fields=['password'])
        audit_log(
            self.request,
            AuditCategory.AUTH,
            f'Kullanıcı şifresi admin tarafından sıfırlandı: {locked_user.username}',
            target=locked_user,
        )
        messages.success(
            self.request,
            _('"%(username)s" kullanıcısının şifresi başarıyla güncellendi.') % {'username': locked_user.username},
        )
        return redirect('identity:user_detail', pk=locked_user.pk)

# Kullanıcı silme (ADMIN): hesap kalıcı silinir; ilişkili kayıtlar FK SET_NULL ile kalır.
@login_required
@require_POST
def user_delete_view(request, pk):
    if request.user.role != Role.ADMIN:
        return HttpResponseForbidden('Bu işlem için yetkiniz bulunmamaktadır.')

    with transaction.atomic():
        active_admin_pks = lock_active_admins_and_target(pk)
        user = get_object_or_404(User.objects.select_for_update(of=('self',), no_key=True), pk=pk)

        if user == request.user:
            messages.warning(request, 'Kendi hesabınızı silemezsiniz.')
            return redirect('identity:user_detail', pk=pk)

        if user.pk in active_admin_pks and len(active_admin_pks) <= 1:
            messages.error(request, 'Sistemdeki son aktif admin hesabı silinemez.')
            return redirect('identity:user_detail', pk=pk)

        if request.user.pk not in active_admin_pks:
            return HttpResponseForbidden(_('Bu işlem için yetkiniz bulunmamaktadır.'))
        username = user.username
        release_assigned_tickets(
            [user],
            actor=request.user,
            reason='Atanan personel silindiği için atama kaldırıldı.',
            request=request,
        )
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
        active_admin_pks = lock_active_admins_and_target(pk)
        user = get_object_or_404(User.objects.select_for_update(of=('self',), no_key=True), pk=pk)
        if user == request.user:
            messages.warning(request, 'Kendi hesabınızı deaktif edemezsiniz.')
            return redirect('identity:user_detail', pk=pk)

        if user.pk in active_admin_pks and len(active_admin_pks) <= 1:
            messages.error(request, _('Sistemdeki son aktif admin hesabı deaktif edilemez.'))
            return redirect('identity:user_detail', pk=pk)
        if request.user.pk not in active_admin_pks:
            return HttpResponseForbidden(_('Bu işlem için yetkiniz bulunmamaktadır.'))
        if user.is_active:
            user.is_active = False
            user.save(update_fields=['is_active'])
            release_assigned_tickets(
                [user],
                actor=request.user,
                reason='Atanan personel deaktif edildiği için atama kaldırıldı.',
                request=request,
            )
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
        parsed = parse_pk(raw_id)
        if parsed is None:
            messages.error(request, 'Geçersiz kullanıcı seçimi.')
            return redirect('identity:user_list')
        user_ids.append(parsed)

    if action == 'approve':
        with transaction.atomic():
            locked_users = list(
                User.objects
                .select_for_update(of=('self',))
                .filter(Q(pk__in=user_ids, is_active=False) | Q(pk=request.user.pk, role=Role.ADMIN, is_active=True))
                .order_by('pk')
            )
            if not any(u.pk == request.user.pk and u.is_active and u.is_admin for u in locked_users):
                return HttpResponseForbidden(_('Bu işlem için yetkiniz bulunmamaktadır.'))
            locked_inactive = [u for u in locked_users if not u.is_active]
            to_approve = [u for u in locked_inactive if u.last_login is None]
            skipped_count = len(locked_inactive) - len(to_approve)
            count = len(to_approve)
            if to_approve:
                User.objects.filter(pk__in=[u.pk for u in to_approve]).update(is_active=True)
                for u in to_approve:
                    u.is_active = True
                    audit_log(
                        request,
                        AuditCategory.USER,
                        f'Toplu onay ile kullanıcı aktif edildi: {u.username}',
                        target=u,
                    )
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
            locked_users = list(
                User.objects
                .select_for_update(of=('self',), no_key=True)
                .filter(
                    Q(role=Role.ADMIN, is_active=True)
                    | Q(pk__in=user_ids, is_active=True)
                )
                .order_by('pk')
            )
            active_admin_pks = {u.pk for u in locked_users if u.role == Role.ADMIN}
            selected_id_set = set(user_ids) - {request.user.pk}
            targets = [u for u in locked_users if u.pk in selected_id_set]
            target_pks = {u.pk for u in targets}
            if active_admin_pks and not (active_admin_pks - target_pks):
                messages.error(request, 'Sistemdeki son aktif admin hesabı deaktif edilemez.')
                return redirect('identity:user_list')
            if request.user.pk not in active_admin_pks:
                return HttpResponseForbidden(_('Bu işlem için yetkiniz bulunmamaktadır.'))
            count = len(targets)
            if targets:
                User.objects.filter(pk__in=target_pks).update(
                    is_active=False, session_revision=uuid.uuid4(),
                )
                release_assigned_tickets(
                    targets,
                    actor=request.user,
                    reason='Atanan personel deaktif edildiği için atama kaldırıldı.',
                    request=request,
                )
                for u in targets:
                    u.is_active = False
                    audit_log(
                        request,
                        AuditCategory.USER,
                        f'Toplu işlem ile kullanıcı deaktif edildi: {u.username}',
                        target=u,
                    )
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
        if request.user.pk not in lock_active_admins_and_target(pk):
            return HttpResponseForbidden(_('Bu işlem için yetkiniz bulunmamaktadır.'))
        user = get_object_or_404(User.objects.select_for_update(of=('self',)), pk=pk)
        user.is_active = True
        user.save(update_fields=['is_active'])
        audit_log(request, AuditCategory.USER,
                  f'Kullanıcı onaylandı: {user.username}', target=user)

    messages.success(request, f'"{user.username}" kullanıcısı onaylandı ve aktif edildi.')
    return redirect('identity:user_list')
