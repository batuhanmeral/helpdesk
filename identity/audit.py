import ipaddress

from django.conf import settings

from .models import AuditLog


AuditCategory = AuditLog.Category


def _parse_ip(value):
    if isinstance(value, (ipaddress.IPv4Address, ipaddress.IPv6Address)):
        return value
    text = (value or '').strip()
    if not text or '%' in text:
        return None
    try:
        address = ipaddress.ip_address(text)
        if isinstance(address, ipaddress.IPv6Address) and address.ipv4_mapped:
            return address.ipv4_mapped
        return address
    except ValueError:
        return None


def _trusted_proxy_ips():
    trusted = set()
    for entry in getattr(settings, 'TRUSTED_PROXIES', ()):
        parsed = _parse_ip(entry)
        if parsed is not None:
            trusted.add(parsed)
    return trusted


def _client_ip(request):
    if not request:
        return None
    remote_ip = _parse_ip(request.META.get('REMOTE_ADDR'))
    if remote_ip is None:
        return None
    trusted = _trusted_proxy_ips()
    if remote_ip not in trusted:
        return str(remote_ip)
    xff = request.META.get('HTTP_X_FORWARDED_FOR', '')
    if not xff or not xff.strip():
        return str(remote_ip)
    leftmost = None
    for entry in reversed(xff.split(',')):
        ip = _parse_ip(entry)
        if ip is None:
            return None
        if ip not in trusted:
            return str(ip)
        leftmost = ip
    return str(leftmost)


def audit_log(request, category, action, target=None, actor=None,
              department=None, ticket=None):
    if actor is None and request is not None:
        u = getattr(request, 'user', None)
        if u is not None and u.is_authenticated:
            actor = u

    target_repr = ''
    if target is not None:
        try:
            target_repr = str(target)[:200]
        except Exception:
            target_repr = ''

    AuditLog.objects.create(
        actor=actor,
        category=category,
        action=action[:300],
        target_repr=target_repr,
        department=department,
        ticket=ticket,
        ip_address=_client_ip(request),
    )
