"""Registration quota and the audit entries that count toward it."""

from datetime import timedelta

from django.core.cache import cache
from django.db import transaction
from django.utils import timezone

from notifications.models import Notification

from .audit import AuditCategory, _client_ip, audit_log
from .locking import lock_identity_key
from .models import AuditLog, Role, User


REGISTER_RATE_LIMIT = 10
REGISTER_RATE_WINDOW = 60 * 60
REGISTER_AUDIT_PREFIX = 'Yeni kullanıcı kaydı (onay bekliyor): '


def _registration_limit_reached(request):
    ip = _client_ip(request)
    key = f'identity:register:{ip or "unknown"}'

    def at_limit():
        recent = AuditLog.objects.filter(
            category=AuditCategory.USER, action__startswith=REGISTER_AUDIT_PREFIX,
            ip_address=ip, created_at__gt=timezone.now() - timedelta(seconds=REGISTER_RATE_WINDOW),
        )
        return recent[REGISTER_RATE_LIMIT - 1:].exists()

    # A busy worker can reject without waiting for the lock. Only committed
    # registrations count, even after cache eviction or a transaction rollback.
    if cache.add(key, 1, timeout=REGISTER_RATE_WINDOW):
        attempts = 1
    else:
        try:
            attempts = cache.incr(key)
        except ValueError:
            attempts = 1
    if attempts > REGISTER_RATE_LIMIT and at_limit():
        return True
    lock_identity_key('identity.register', ip or 'unknown')
    return at_limit()


@transaction.atomic
def register_pending_user(request, form):
    """Save a validated registration and notify admins, or return None at quota."""
    if _registration_limit_reached(request):
        return None

    requested_role = form.cleaned_data.get('role') or Role.EMPLOYEE
    new_user = form.save()
    request_summary = f'istenen rol: {Role(requested_role).label}'
    if new_user.department:
        request_summary += f', departman: {new_user.department.name}'
    audit_log(request, AuditCategory.USER,
              f'{REGISTER_AUDIT_PREFIX}{new_user.username} ({request_summary})',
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
    return new_user
