"""User mutations lock the username first, then user rows in primary key order."""

from django.db import connection
from django.db.models import Q

from .models import Role, User


def lock_identity_key(namespace, value):
    # Serialize checks for keys that may not have a row yet, across Gunicorn workers.
    if connection.vendor == 'postgresql':
        with connection.cursor() as cursor:
            cursor.execute(
                'SELECT pg_advisory_xact_lock(hashtext(%s), hashtext(upper(%s)))',
                [namespace, value],
            )


def lock_username(username):
    # Take this lock before user rows, including admins who receive notifications.
    username = username.strip()
    if username and len(username) <= 150 and '\x00' not in username:
        lock_identity_key('identity.username', User.normalize_username(username))


def lock_active_admins_and_target(target_pk, *, actor_pk=None):
    # Lock the target in the same order as bulk deactivation, even for a non-admin.
    scope = Q(role=Role.ADMIN, is_active=True) | Q(pk=target_pk)
    if actor_pk is not None:
        scope |= Q(pk=actor_pk)
    rows = (
        User.objects
        .select_for_update(of=('self',))
        .filter(scope)
        .order_by('pk')
        .values_list('pk', 'role', 'is_active')
    )
    return {pk for pk, role, active in rows if active and role == Role.ADMIN}
