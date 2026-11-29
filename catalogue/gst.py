"""GST slab handling.

GST slabs change. This module deliberately does not hard-code them as choices.
Rates are range-checked, and anything outside ALLOWED_GST_SLABS is logged as a
warning, not rejected.
"""
import logging

from django.core.exceptions import ValidationError

logger = logging.getLogger(__name__)

# VERIFY with CA before launch
ALLOWED_GST_SLABS = (0, 5, 12, 18, 28)

MAX_GST_RATE = 40


def validate_gst_rate(value):
    if value is None or not (0 <= value <= MAX_GST_RATE):
        raise ValidationError(f'GST rate must be between 0 and {MAX_GST_RATE} percent.')
    if value not in ALLOWED_GST_SLABS:
        logger.warning('GST rate %s%% is not in ALLOWED_GST_SLABS; confirm with the CA.', value)
