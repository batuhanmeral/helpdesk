"""Current-password failure quota and the audit entries that count toward it."""

from datetime import timedelta

from django.utils import timezone

from .audit import AuditCategory, _client_ip, audit_log
from .models import AuditLog


PASSWORD_ATTEMPT_LIMIT = 5
PASSWORD_ATTEMPT_WINDOW = 15 * 60
PASSWORD_CHANGE_FAILED_ACTION = 'Hatalı mevcut şifre (şifre değiştirme)'
PROFILE_DELETE_FAILED_ACTION = 'Hatalı mevcut şifre (hesap kapatma)'
FAILED_PASSWORD_ACTIONS = (
    PASSWORD_CHANGE_FAILED_ACTION,
    PROFILE_DELETE_FAILED_ACTION,
)


def password_attempt_limit_reached(request, user):
    """Return True when the locked user has reached the recent failure limit.

    Failures count per IP address, like the login lockout, so a stolen session
    elsewhere cannot keep the owner from changing the password. A login proves
    that the password is known and starts a new count.
    """
    since = timezone.now() - timedelta(seconds=PASSWORD_ATTEMPT_WINDOW)
    if user.last_login and user.last_login > since:
        since = user.last_login
    recent = AuditLog.objects.filter(
        actor=user,
        category=AuditCategory.AUTH,
        action__in=FAILED_PASSWORD_ACTIONS,
        ip_address=_client_ip(request),
        created_at__gt=since,
    )
    return recent[PASSWORD_ATTEMPT_LIMIT - 1:].exists()


def record_failed_password_attempt(request, user, action):
    """Record one wrong current-password attempt for a logged-in user."""
    if action not in FAILED_PASSWORD_ACTIONS:
        raise ValueError(f'Unexpected failed-password action: {action!r}')
    audit_log(
        request,
        AuditCategory.AUTH,
        action,
        actor=user,
        target=user,
    )
