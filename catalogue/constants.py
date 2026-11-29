"""Catalogue-wide constants. Documents here are required of every seller, in any category."""

WHOLE_SELLER_MANDATORY = ['PAN', 'BANK_PROOF', 'ADDRESS_PROOF']

# Product moderation and sell-side gating use these states; see catalogue.services.
PRODUCT_DRAFT = 'DRAFT'
PRODUCT_SUBMITTED = 'SUBMITTED'
PRODUCT_NEEDS_CHANGES = 'NEEDS_CHANGES'
PRODUCT_APPROVED = 'APPROVED'
PRODUCT_REJECTED = 'REJECTED'
PRODUCT_LIVE = 'LIVE'
PRODUCT_PAUSED = 'PAUSED'
PRODUCT_ARCHIVED = 'ARCHIVED'

PRODUCT_STATUS_CHOICES = [
    (PRODUCT_DRAFT, 'Draft'),
    (PRODUCT_SUBMITTED, 'Submitted'),
    (PRODUCT_NEEDS_CHANGES, 'Needs changes'),
    (PRODUCT_APPROVED, 'Approved'),
    (PRODUCT_REJECTED, 'Rejected'),
    (PRODUCT_LIVE, 'Active (live)'),
    (PRODUCT_PAUSED, 'Paused (stopped)'),
    (PRODUCT_ARCHIVED, 'Archived'),
]

MAX_CATEGORY_DEPTH = 2
