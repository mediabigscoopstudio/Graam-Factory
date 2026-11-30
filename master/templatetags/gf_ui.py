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
    # Orders, payments, refunds, returns, transfers, webhooks. Pink means a person needs to look.
    'PENDING_PAYMENT': 'cream', 'PLACED': 'cream', 'PAID': 'lime', 'ACCEPTED': 'lime', 'PACKED': 'lime',
    'DISPATCHED': 'lime', 'DELIVERED': 'green', 'CANCELLED': 'ink',
    'PENDING': 'cream', 'CAPTURED': 'green', 'FAILED': 'pink',
    'PENDING_APPROVAL': 'pink', 'PROCESSING': 'pink', 'PROCESSED': 'green',
    'REQUESTED': 'lime', 'CHECK_IN_PROGRESS': 'lime', 'REFUNDED': 'green',
    'CREATED': 'cream', 'ON_HOLD': 'lime', 'RELEASED': 'green', 'REVERSED': 'ink', 'PARTIALLY_REVERSED': 'pink',
    'RECEIVED': 'cream', 'IGNORED': 'white', 'NEEDS_REVIEW': 'pink',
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


@register.simple_tag
def attention_badge():
    """A small count beside "Needs attention" when something is waiting. Silent if the count cannot be worked out."""
    from django.utils.html import format_html

    from master.commerce import attention_count
    try:
        count = attention_count()
    except Exception:
        return ''
    return format_html(' <span class="gf-chip gf-chip--pink" aria-label="{} item(s) need attention">{}</span>', count, count) if count else ''


@register.simple_tag
def qualify_badge():
    """How many submitted products are waiting to be qualified."""
    from django.utils.html import format_html

    from master.selectors import qualify_count
    try:
        count = qualify_count()
    except Exception:
        return ''
    return format_html(' <span class="gf-chip gf-chip--lime" aria-label="{} waiting">{}</span>', count, count) if count else ''
