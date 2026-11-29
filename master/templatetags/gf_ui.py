from django import template

from master.formatting import age_in_days, format_paise

register = template.Library()

# One mapping for every status in the system. Colour is never the only signal:
# each chip always shows its text label.
CHIP_VARIANTS = {
    'DRAFT': 'cream',
    'PENDING_DOCS': 'cream',
    'UPLOADED': 'cream',
    'DOCS_SUBMITTED': 'lime',
    'UNDER_REVIEW': 'lime',
    'SUBMITTED': 'lime',
    'NEEDS_INFO': 'pink',
    'NEEDS_CHANGES': 'pink',
    'EXPIRED': 'pink',
    'APPROVED': 'green',
    'LIVE': 'live',
    'REJECTED': 'ink',
    'SUSPENDED': 'ink',
    'ARCHIVED': 'ink',
    'PAUSED': 'dashed',
    'SUPERSEDED': 'white',
}


@register.filter
def chip_variant(status):
    return CHIP_VARIANTS.get(status, 'white')


@register.filter
def money(paise):
    return format_paise(paise)


@register.filter
def age(moment):
    days = age_in_days(moment)
    if days is None:
        return '—'
    if days <= 0:
        return 'today'
    return f'{days} day' + ('s' if days != 1 else '')
