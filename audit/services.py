import hashlib
import re

from django.conf import settings

from .models import AuditLog

# A PAN is 5 letters, 4 digits, 1 letter. Anything that looks like one is
# masked before it is written, so raw PANs never reach the audit table.
_PAN_PATTERN = re.compile(r'^[A-Z]{5}[0-9]{4}[A-Z]$')


def mask_pan_values(value):
    """Recursively mask PAN-shaped strings to their last 4 characters."""
    if isinstance(value, dict):
        return {key: mask_pan_values(item) for key, item in value.items()}
    if isinstance(value, list):
        return [mask_pan_values(item) for item in value]
    if isinstance(value, str) and _PAN_PATTERN.match(value):
        return '******' + value[-4:]
    return value


def _hash_ip(request):
    ip = request.META.get('REMOTE_ADDR', '')
    if not ip:
        return ''
    return hashlib.sha256(f'{ip}{settings.SECRET_KEY}'.encode('utf-8')).hexdigest()


def log_action(*, actor, action, target, before=None, after=None, note='', request=None):
    """Append one audit row describing `action` on the model instance `target`.

    Call this inside the same transaction.atomic block as the change it records.
    """
    return AuditLog.objects.create(
        actor=actor if actor is not None and actor.pk is not None else None,
        action=action,
        target_app_label=target._meta.app_label,
        target_model=target._meta.model_name,
        target_id=str(target.pk),
        before=mask_pan_values(before),
        after=mask_pan_values(after),
        note=note,
        ip_hash=_hash_ip(request) if request is not None else '',
    )
