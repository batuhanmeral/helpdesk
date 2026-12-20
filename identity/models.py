import hashlib

from django.conf import settings
from django.contrib.auth.models import AbstractUser
from django.db import models, transaction
from django.dispatch import receiver
from django.utils.translation import gettext_lazy as _

from .validators import (
    validate_avatar_extension,
    validate_avatar_size,
    validate_avatar_content,
)


class Role(models.TextChoices):
    EMPLOYEE = 'EMPLOYEE', _('Çalışan')
    AGENT = 'AGENT', _('Personel')
    MANAGER = 'MANAGER', _('Yönetici')
    ADMIN = 'ADMIN', _('Admin')


class User(AbstractUser):

    avatar = models.ImageField(
        upload_to='avatars/',
        blank=True,
        null=True,
        verbose_name='Profil Fotoğrafı',
        validators=[
            validate_avatar_extension,
            validate_avatar_size,
            validate_avatar_content,
        ],
    )

    phone = models.CharField(
        max_length=20,
        blank=True,
        null=True,
        verbose_name='Telefon Numarası',
    )

    role = models.CharField(
        max_length=20,
        choices=Role.choices,
        default=Role.EMPLOYEE,
        verbose_name='Rol',
    )

    department = models.ForeignKey(
        'departments.Department',
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='personnel',
        verbose_name='Departman',
    )

    class Meta:
        verbose_name = 'Kullanıcı'
        verbose_name_plural = 'Kullanıcılar'
        ordering = ['username']
        indexes = [
            models.Index(fields=['role', 'department', 'is_active'], name='user_role_dept_active_idx'),
        ]

    def __str__(self):
        return f"{self.get_full_name() or self.username} ({self.get_role_display()})"

    def save(self, *args, **kwargs):
        update_fields = kwargs.get('update_fields')
        if update_fields is not None:
            update_fields = set(update_fields)
            kwargs['update_fields'] = update_fields
        if update_fields is None or {'role', 'is_superuser', 'is_staff'} & update_fields:
            if self.is_superuser:
                self.role = Role.ADMIN
                if update_fields is not None:
                    update_fields.add('role')
            self.is_staff = self.role == Role.ADMIN
            if update_fields is not None:
                update_fields.add('is_staff')

        old_avatar = ''
        if self.pk is not None and (update_fields is None or 'avatar' in update_fields):
            old_avatar = (
                User.objects.filter(pk=self.pk).values_list('avatar', flat=True).first()
                or ''
            )

        super().save(*args, **kwargs)

        if old_avatar:
            new_avatar = self.avatar.name if self.avatar else ''
            if old_avatar != new_avatar:
                _schedule_avatar_cleanup(self.avatar.storage, old_avatar)

    @property
    def is_employee(self):
        return self.role == Role.EMPLOYEE

    @property
    def is_agent(self):
        return self.role == Role.AGENT

    @property
    def is_manager(self):
        return self.role == Role.MANAGER

    @property
    def is_admin(self):
        return self.role == Role.ADMIN

    @property
    def avatar_cache_key(self):
        if not self.avatar:
            return ''
        parts = [self.avatar.name]
        try:
            mtime = self.avatar.storage.get_modified_time(self.avatar.name)
        except (OSError, NotImplementedError, ValueError):
            pass
        else:
            parts.append(mtime.isoformat())
        return hashlib.sha256(':'.join(parts).encode()).hexdigest()[:12]


def _schedule_avatar_cleanup(storage, avatar_name):
    if not avatar_name:
        return

    def _cleanup():
        if not User.objects.filter(avatar=avatar_name).exists():
            storage.delete(avatar_name)

    transaction.on_commit(_cleanup)


@receiver(models.signals.post_delete, sender=User)
def _cleanup_deleted_user_avatar(sender, instance, **kwargs):
    avatar_name = instance.avatar.name if instance.avatar else ''
    if avatar_name:
        _schedule_avatar_cleanup(instance.avatar.storage, avatar_name)


class AuditLog(models.Model):
    class Category(models.TextChoices):
        TICKET = 'TICKET', _('Bilet')
        USER = 'USER', _('Kullanıcı')
        DEPARTMENT = 'DEPARTMENT', _('Departman')
        CATEGORY = 'CATEGORY', _('Kategori')
        AUTH = 'AUTH', _('Kimlik Doğrulama')
        OTHER = 'OTHER', _('Diğer')

    actor = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='audit_actions',
        verbose_name='İşlemi Yapan',
    )

    category = models.CharField(
        max_length=20,
        choices=Category.choices,
        default=Category.OTHER,
        verbose_name='Kategori',
    )

    action = models.CharField(max_length=300, verbose_name='Aksiyon')
    target_repr = models.CharField(max_length=200, blank=True, default='', verbose_name='Hedef')
    department = models.ForeignKey(
        'departments.Department',
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='audit_logs',
        verbose_name='İlgili Departman',
    )

    ticket = models.ForeignKey(
        'tickets.Ticket',
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='audit_logs',
        verbose_name='İlgili Bilet',
    )

    ip_address = models.GenericIPAddressField(null=True, blank=True, verbose_name='IP')
    created_at = models.DateTimeField(auto_now_add=True, verbose_name='Tarih')

    class Meta:
        verbose_name = 'Geçmiş Kaydı'
        verbose_name_plural = 'Geçmiş Kayıtları'
        ordering = ['-created_at']
        indexes = [
            models.Index(fields=['-created_at']),
            models.Index(fields=['category', '-created_at']),
            models.Index(fields=['actor', '-created_at']),
        ]

    def __str__(self):
        actor_name = self.actor.username if self.actor else 'Sistem'
        return f'[{self.get_category_display()}] {actor_name}: {self.action[:60]}'
