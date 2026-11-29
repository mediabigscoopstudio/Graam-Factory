"""The one place money and dates are formatted for display. Storage stays integer paise."""
from decimal import Decimal

from django.utils import timezone


def format_paise(paise):
    """1234550 paise -> '₹12,345.50'. Accepts None (shown as an em dash)."""
    if paise is None:
        return '—'
    rupees = Decimal(paise) / Decimal(100)
    return f'₹{rupees:,.2f}'


def age_in_days(moment):
    if moment is None:
        return None
    return (timezone.now() - moment).days
