"""GST rate validation.

The seller chooses the GST rate for each variant. The platform only checks
that it is a plausible percentage. It does not enforce a slab list, because
slabs change.
"""
from django.core.exceptions import ValidationError

MAX_GST_RATE = 40


def validate_gst_rate(value):
    if value is None or not (0 <= value <= MAX_GST_RATE):
        raise ValidationError(f'GST rate must be between 0 and {MAX_GST_RATE} percent.')
