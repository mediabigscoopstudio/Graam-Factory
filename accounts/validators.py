"""Format validators shared across apps (seller KYC, shipping, catalogue)."""
from django.core.validators import RegexValidator

validate_pan = RegexValidator(
    r'^[A-Z]{5}[0-9]{4}[A-Z]$',
    'Enter a valid 10-character PAN (for example ABCDE1234F).',
)

validate_gstin = RegexValidator(
    r'^[0-9]{2}[A-Z]{5}[0-9]{4}[A-Z][1-9A-Z]Z[0-9A-Z]$',
    'Enter a valid 15-character GSTIN.',
)

validate_e164_phone = RegexValidator(
    r'^\+[1-9][0-9]{7,14}$',
    'Enter a phone number in international format, for example +919876543210.',
)

validate_pincode = RegexValidator(
    r'^[1-9][0-9]{5}$',
    'Enter a valid 6-digit PIN code.',
)
