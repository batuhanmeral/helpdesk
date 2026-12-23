from django import forms
from django.contrib.auth.mixins import LoginRequiredMixin
from django.contrib.auth.decorators import login_required
from django.core.exceptions import PermissionDenied
from django.db import IntegrityError, transaction
from django.db.models import Count, Q
from django.shortcuts import get_object_or_404, redirect
from django.views.decorators.http import require_POST
from django.views.generic import ListView, CreateView, DetailView, UpdateView
from django.urls import reverse_lazy
from django.utils.translation import gettext as _
from django.http import JsonResponse, HttpResponseForbidden
from django.contrib import messages

from identity.models import User, Role
from identity.locking import lock_active_admins_and_target
from config.deletion import AuditedDeleteView
from identity.permissions import AdminRequiredMixin, ManagerOrAdminRequiredMixin
from identity.validators import parse_pk
from identity.audit import audit_log, AuditCategory
from tickets.assignments import release_assigned_tickets
from tickets.models import Status, Ticket

from .models import Department, Category

class DepartmentForm(forms.ModelForm):
    class Meta:
        model = Department
        fields = ['name', 'description', 'auto_assign_enabled']


class CategoryForm(forms.ModelForm):
    class Meta:
        model = Category
        fields = ['name', 'description']

    def __init__(self, *args, department=None, **kwargs):
        super().__init__(*args, **kwargs)
        if department is not None:
            self.instance.department = department

    def clean_name(self):
        name = self.cleaned_data['name']
        if self.instance.department_id is not None:
            qs = Category.objects.filter(
                department_id=self.instance.department_id,
                name=name,
            )
            if self.instance.pk is not None:
                qs = qs.exclude(pk=self.instance.pk)
            if qs.exists():
                raise forms.ValidationError(
                    'Bu departmanda bu isimde bir kategori zaten mevcut.'
                )
        return name


# Departman listeleme — MANAGER doğrudan kendi departmanına yönlendirilir
class DepartmentListView(LoginRequiredMixin, ListView):
    model = Department
    template_name = 'departments/department_list.html'
    context_object_name = 'departments'

    def dispatch(self, request, *args, **kwargs):
        if request.user.is_authenticated and request.user.role == Role.MANAGER:
            if request.user.department_id:
                return redirect('departments:department_detail', pk=request.user.department_id)
        return super().dispatch(request, *args, **kwargs)

    def get_queryset(self):
        return (
            Department.objects
            .prefetch_related('categories')
            .annotate(
                manager_count=Count(
                    'personnel',
                    filter=Q(personnel__role=Role.MANAGER, personnel__is_active=True),
                    distinct=True,
                ),
                agent_count=Count(
                    'personnel',
                    filter=Q(personnel__role=Role.AGENT, personnel__is_active=True),
                    distinct=True,
                ),
                employee_count=Count(
                    'personnel',
                    filter=Q(personnel__role=Role.EMPLOYEE, personnel__is_active=True),
                    distinct=True,
                ),
            )
        )


# Departman detay — kategoriler, yöneticiler, üyeler
class DepartmentDetailView(LoginRequiredMixin, DetailView):
    model = Department
    template_name = 'departments/department_detail.html'
    context_object_name = 'department'

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context['categories'] = (
            self.object.categories
            .annotate(ticket_count=Count('tickets'))
            .order_by('name')
        )
        context['managers'] = User.objects.filter(
            department=self.object, role=Role.MANAGER,
        ).order_by('first_name', 'last_name', 'username')
        context['members'] = User.objects.filter(
            department=self.object,
            role__in=[Role.AGENT, Role.EMPLOYEE],
        ).order_by('role', 'first_name', 'last_name')

        # Etiketler enum'dan alınır: burada kopyalamak hem çeviriyi atlıyor
        # hem de Role ile sessizce ayrışma riski yaratıyordu.
        context['role_choices'] = [
            (Role.EMPLOYEE, Role.EMPLOYEE.label),
            (Role.AGENT, Role.AGENT.label),
            (Role.MANAGER, Role.MANAGER.label),
        ]
        user = self.request.user
        if user.role == Role.ADMIN or (
            user.role == Role.MANAGER and user.department_id == self.object.pk
        ):
            context['available_personnel'] = User.objects.filter(
                role=Role.AGENT,
                department__isnull=True,
                is_active=True,
            ).order_by('first_name', 'last_name', 'username')
        return context


# Yeni departman oluşturma — Sadece ADMIN
class DepartmentCreateView(AdminRequiredMixin, CreateView):
    model = Department
    template_name = 'departments/department_form.html'
    form_class = DepartmentForm
    success_url = reverse_lazy('departments:department_list')

    def form_valid(self, form):
        with transaction.atomic():
            response = super().form_valid(form)
            audit_log(self.request, AuditCategory.DEPARTMENT,
                      f'Departman oluşturuldu: {self.object.name}',
                      target=self.object, department=self.object)
        messages.success(self.request, f'"{self.object.name}" departmanı başarıyla oluşturuldu.')
        return response


# Departman güncelleme — ADMIN veya departmanın MANAGER'ı (sadece ad/açıklama)
class DepartmentUpdateView(ManagerOrAdminRequiredMixin, UpdateView):
    model = Department
    template_name = 'departments/department_form.html'
    form_class = DepartmentForm

    def get_queryset(self):
        qs = super().get_queryset()
        user = self.request.user
        if user.role == Role.MANAGER:
            if not user.department_id:
                return qs.none()
            qs = qs.filter(pk=user.department_id)
        return qs

    def get_success_url(self):
        return reverse_lazy('departments:department_detail', kwargs={'pk': self.object.pk})

    def form_valid(self, form):
        with transaction.atomic():
            response = super().form_valid(form)
            audit_log(self.request, AuditCategory.DEPARTMENT,
                      f'Departman güncellendi: {self.object.name}',
                      target=self.object, department=self.object)
        messages.success(self.request, f'"{self.object.name}" departmanı başarıyla güncellendi.')
        return response


# Departman silme — Sadece ADMIN
class DepartmentDeleteView(AdminRequiredMixin, AuditedDeleteView):
    model = Department
    template_name = 'departments/department_confirm_delete.html'
    context_object_name = 'department'
    success_url = reverse_lazy('departments:department_list')

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context['in_progress_count'] = self.object.tickets.filter(
            status=Status.IN_PROGRESS,
        ).count()
        return context

    def form_valid(self, form):
        # Other transactions lock user, then ticket, and then reference the
        # department through the audit log, so another order can deadlock.
        list(
            User.objects
            .select_for_update(of=('self',), no_key=True)
            .filter(department_id=self.object.pk)
            .order_by('pk')
            .values_list('pk', flat=True)
        )
        list(
            Ticket.objects
            .select_for_update(of=('self',))
            .filter(department_id=self.object.pk)
            .order_by('pk')
            .values_list('pk', flat=True)
        )
        self.object = get_object_or_404(
            Department.objects.select_for_update(of=('self',)),
            pk=self.object.pk,
        )
        in_progress_count = Ticket.objects.filter(
            department_id=self.object.pk,
            status=Status.IN_PROGRESS,
        ).count()
        if in_progress_count:
            messages.error(
                self.request,
                _(
                    'Bu departmanda işlemde olan %(count)s bilet var. '
                    'Departmanı silmek için önce bu biletleri başka bir departmana aktarın.'
                ) % {'count': in_progress_count},
            )
            return redirect('departments:department_delete', pk=self.object.pk)

        department_name = self.object.name
        response = super().form_valid(form)
        audit_log(self.request, AuditCategory.DEPARTMENT,
                  f'Departman silindi: {department_name}', target=department_name)
        messages.success(self.request, f'"{department_name}" departmanı başarıyla silindi.')
        return response


class CategoryScopeMixin:
    def get_queryset(self):
        qs = super().get_queryset()
        user = self.request.user
        if user.role == Role.MANAGER:
            if not user.department_id:
                return qs.none()
            qs = qs.filter(department__isnull=False, department_id=user.department_id)
        return qs


# Kategori oluşturma — Manager veya Admin (departmana bağlı)
class CategoryCreateView(ManagerOrAdminRequiredMixin, CreateView):
    model = Category
    template_name = 'departments/category_form.html'
    form_class = CategoryForm

    def _get_scoped_department(self):
        department = get_object_or_404(Department, pk=self.kwargs['dept_pk'])
        user = self.request.user
        if user.role == Role.MANAGER and (
            not user.department_id or user.department_id != department.pk
        ):
            raise PermissionDenied('Bu departmanda kategori oluşturma yetkiniz yok.')
        return department

    def dispatch(self, request, *args, **kwargs):
        if not request.user.is_authenticated:
            return self.handle_no_permission()
        if request.user.role not in (Role.MANAGER, Role.ADMIN):
            return HttpResponseForbidden('Bu sayfaya erişim yetkiniz bulunmamaktadır.')
        self.department = self._get_scoped_department()
        return super().dispatch(request, *args, **kwargs)

    def get_form_kwargs(self):
        kwargs = super().get_form_kwargs()
        kwargs['department'] = self.department
        return kwargs

    def form_valid(self, form):
        form.instance.department = self.department
        try:
            with transaction.atomic():
                response = super().form_valid(form)
                audit_log(self.request, AuditCategory.CATEGORY,
                          f'Kategori oluşturuldu: {self.object.name}',
                          target=self.object, department=self.object.department)
        except IntegrityError:
            form.add_error('name', 'Bu departmanda bu isimde bir kategori zaten mevcut.')
            return self.form_invalid(form)
        messages.success(self.request, f'"{self.object.name}" kategorisi başarıyla oluşturuldu.')
        return response

    def get_success_url(self):
        return reverse_lazy('departments:department_detail', kwargs={'pk': self.department.pk})

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context['department'] = self.department
        return context


# Kategori güncelleme — Manager veya Admin
class CategoryUpdateView(ManagerOrAdminRequiredMixin, CategoryScopeMixin, UpdateView):
    model = Category
    template_name = 'departments/category_form.html'
    form_class = CategoryForm

    def get_success_url(self):
        return reverse_lazy('departments:department_detail', kwargs={'pk': self.object.department_id})

    def form_valid(self, form):
        try:
            with transaction.atomic():
                response = super().form_valid(form)
                audit_log(self.request, AuditCategory.CATEGORY,
                          f'Kategori güncellendi: {self.object.name}',
                          target=self.object, department=self.object.department)
        except IntegrityError:
            form.add_error('name', 'Bu departmanda bu isimde bir kategori zaten mevcut.')
            return self.form_invalid(form)
        messages.success(self.request, f'"{self.object.name}" kategorisi başarıyla güncellendi.')
        return response

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context['department'] = self.object.department
        return context


# Kategori silme — Manager veya Admin
class CategoryDeleteView(ManagerOrAdminRequiredMixin, CategoryScopeMixin, AuditedDeleteView):
    model = Category
    template_name = 'departments/category_confirm_delete.html'
    context_object_name = 'category'

    def get_success_url(self):
        return reverse_lazy('departments:department_detail', kwargs={'pk': self.object.department_id})

    def form_valid(self, form):
        category_name = self.object.name
        dept = self.object.department
        response = super().form_valid(form)
        audit_log(self.request, AuditCategory.CATEGORY,
                  f'Kategori silindi: {category_name}',
                  target=category_name, department=dept)
        messages.success(self.request, f'"{category_name}" kategorisi başarıyla silindi.')
        return response


# Departmana ait kategorileri JSON olarak döndürür
@login_required
def department_categories_api(request, pk):
    categories = Category.objects.filter(department_id=pk).values('id', 'name')
    return JsonResponse(list(categories), safe=False)


def _can_manage_members(actor, department):
    return actor is not None and actor.is_active and (
        actor.role == Role.ADMIN or (actor.role == Role.MANAGER and actor.department_id == department.pk)
    )


# Departmana personel ekleme — Admin veya departmanın yöneticisi
@login_required
@require_POST
def department_add_personnel(request, pk):
    department = get_object_or_404(Department, pk=pk)

    if not _can_manage_members(request.user, department):
        return HttpResponseForbidden('Bu departmana personel ekleme yetkiniz yok.')

    user_id = request.POST.get('user_id')
    if not user_id:
        messages.error(request, 'Lütfen bir personel seçin.')
        return redirect('departments:department_detail', pk=pk)

    user_pk = parse_pk(user_id)
    if user_pk is None:
        messages.error(request, 'Seçilen kullanıcı uygun değil veya zaten bir departmana atanmış.')
        return redirect('departments:department_detail', pk=pk)

    with transaction.atomic():
        members = {
            member.pk: member for member in User.objects.select_for_update()
            .filter(pk__in=[request.user.pk, user_pk]).order_by('pk')
        }
        actor = members.get(request.user.pk)
        if not _can_manage_members(actor, department):
            return HttpResponseForbidden('Bu departmana personel ekleme yetkiniz yok.')
        user = members.get(user_pk)
        if not user or not user.is_active or user.role != Role.AGENT or user.department_id is not None:
            messages.error(request, 'Seçilen kullanıcı uygun değil veya zaten bir departmana atanmış.')
            return redirect('departments:department_detail', pk=pk)

        user.department = department
        user.save(update_fields=['department'])
        audit_log(request, AuditCategory.DEPARTMENT,
                  f'Personel eklendi: {user.username} → {department.name}',
                  target=user, department=department)
    messages.success(
        request,
        f'"{user.get_full_name() or user.username}" "{department.name}" departmanına eklendi.',
    )
    return redirect('departments:department_detail', pk=pk)


# Üye rolü değiştir: ADMIN her geçişi yapar; MANAGER yükseltir ama MANAGER düşüremez.
@login_required
@require_POST
def department_change_member_role(request, pk, user_pk):
    department = get_object_or_404(Department, pk=pk)

    if not _can_manage_members(request.user, department):
        return HttpResponseForbidden('Bu departmanda rol değiştirme yetkiniz yok.')

    with transaction.atomic():
        active_admin_pks = lock_active_admins_and_target(user_pk, actor_pk=request.user.pk)
        actor = User.objects.filter(pk=request.user.pk).first()
        is_admin = request.user.pk in active_admin_pks
        target_user = get_object_or_404(
            User.objects.select_for_update(of=('self',), no_key=True),
            pk=user_pk,
            department=department,
        )

        if target_user == request.user:
            messages.warning(request, 'Kendi rolünüzü değiştiremezsiniz.')
            return redirect('departments:department_detail', pk=pk)

        if target_user.is_superuser and not is_admin:
            return HttpResponseForbidden('Yönetici ve Admin rollerini sadece Admin değiştirebilir.')

        if target_user.is_superuser:
            messages.error(request, 'Süper kullanıcının rolü değiştirilemez.')
            return redirect('departments:department_detail', pk=pk)

        new_role = request.POST.get('role', '')
        if new_role not in (Role.EMPLOYEE, Role.AGENT, Role.MANAGER):
            messages.error(request, 'Geçersiz rol.')
            return redirect('departments:department_detail', pk=pk)

        if target_user.role == new_role:
            messages.info(request, f'{target_user.get_full_name() or target_user.username} zaten bu rolde.')
            return redirect('departments:department_detail', pk=pk)

        if request.user.is_admin and target_user.pk in active_admin_pks and len(active_admin_pks) <= 1:
            messages.error(request, 'Sistemdeki son aktif adminin rolü değiştirilemez.')
            return redirect('departments:department_detail', pk=pk)

        if target_user.role in (Role.MANAGER, Role.ADMIN) and not is_admin:
            return HttpResponseForbidden('Yönetici ve Admin rollerini sadece Admin değiştirebilir.')

        if not _can_manage_members(actor, department):
            return HttpResponseForbidden('Bu departmanda rol değiştirme yetkiniz yok.')

        old_role = target_user.get_role_display()
        target_user.role = new_role
        target_user.save(update_fields=['role'])

        if new_role == Role.EMPLOYEE:
            release_assigned_tickets(
                [target_user],
                actor=actor,
                reason='Atanan personelin rolü değiştirildiği için atama kaldırıldı.',
                request=request,
            )

        new_role_display = dict(Role.choices).get(new_role, new_role)
        audit_log(request, AuditCategory.USER,
                  f'Kullanıcı rolü değiştirildi: {target_user.username} ({old_role} → {new_role_display})',
                  target=target_user, department=department)
    messages.success(
        request,
        f'"{target_user.get_full_name() or target_user.username}" rolü '
        f'"{new_role_display}" olarak güncellendi.',
    )
    return redirect('departments:department_detail', pk=pk)
