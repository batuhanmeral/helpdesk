import os
import re

from django.core.exceptions import ValidationError


AVATAR_ALLOWED_EXTENSIONS = ['.jpg', '.jpeg', '.png', '.webp']

AVATAR_MAX_FILE_SIZE = 2 * 1024 * 1024

_IMAGE_SIGNATURES = {
    b'\x89PNG\r\n\x1a\n': '.png',
    b'\xff\xd8\xff': '.jpg',
    b'RIFF': '.webp',
}


def validate_avatar_extension(value):
    ext = os.path.splitext(value.name)[1].lower()
    if ext not in AVATAR_ALLOWED_EXTENSIONS:
        allowed = ', '.join(AVATAR_ALLOWED_EXTENSIONS)
        raise ValidationError(
            f'Geçersiz görsel formatı. İzin verilen türler: {allowed}'
        )


def validate_avatar_size(value):
    if value.size > AVATAR_MAX_FILE_SIZE:
        max_mb = AVATAR_MAX_FILE_SIZE // (1024 * 1024)
        raise ValidationError(
            f'Görsel boyutu {max_mb} MB sınırını aşıyor. '
            f'Mevcut: {value.size / (1024 * 1024):.1f} MB'
        )


def validate_avatar_content(value):
    header = value.read(12)
    value.seek(0)

    ext = os.path.splitext(value.name)[1].lower()

    if header.startswith(b'RIFF') and header[8:12] == b'WEBP':
        if ext == '.webp':
            return
        raise ValidationError('Dosya içeriği uzantı ile uyuşmuyor.')

    for magic, expected_ext in _IMAGE_SIGNATURES.items():
        if expected_ext == '.webp':
            continue
        if header.startswith(magic):
            if expected_ext == '.jpg' and ext in ('.jpg', '.jpeg'):
                return
            if ext == expected_ext:
                return

    raise ValidationError('Geçerli bir görsel dosyası yükleyin (PNG, JPG, WEBP).')


_MAX_PK = (1 << 63) - 1


def parse_pk(value):
    if value is None:
        return None
    text = str(value).strip()
    if not text.isascii() or not text.isdigit():
        return None
    text = text.lstrip('0')
    if not text or len(text) > 19:
        return None
    pk = int(text)
    if pk <= 0 or pk > _MAX_PK:
        return None
    return pk


PHONE_DIGIT_COUNT = 11


def normalize_phone(phone):
    phone = (phone or '').strip()
    if not phone:
        return None
    digits = re.sub(r'\D', '', phone)
    if len(digits) != PHONE_DIGIT_COUNT:
        raise ValidationError(
            f'Telefon numarası {PHONE_DIGIT_COUNT} haneli olmalıdır (ör. 05XX XXX XX XX).'
        )
    if not digits.startswith('0'):
        raise ValidationError('Telefon numarası "0" ile başlamalıdır.')
    return digits
