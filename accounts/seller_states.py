"""Seller approval state machine.

Transitions are data, not code. `accounts.services.transition_seller` is the
only code path allowed to change `SellerProfile.approval_status`.

Each allowed edge is tagged with who may drive it:
- SELLER: the seller who owns the profile.
- STAFF:  ADMIN or SUPER_ADMIN (the master portal).
"""

from accounts.permissions import ADMIN, SUPER_ADMIN

DRAFT = 'DRAFT'
DOCS_SUBMITTED = 'DOCS_SUBMITTED'
UNDER_REVIEW = 'UNDER_REVIEW'
NEEDS_INFO = 'NEEDS_INFO'
APPROVED = 'APPROVED'
REJECTED = 'REJECTED'
SUSPENDED = 'SUSPENDED'

APPROVAL_STATUS_CHOICES = [
    (DRAFT, 'Draft'),
    (DOCS_SUBMITTED, 'Documents submitted'),
    (UNDER_REVIEW, 'Under review'),
    (NEEDS_INFO, 'Needs information'),
    (APPROVED, 'Approved'),
    (REJECTED, 'Rejected'),
    (SUSPENDED, 'Suspended'),
]

SELLER = 'SELLER'
STAFF = 'STAFF'

TRANSITIONS = {
    (DRAFT, DOCS_SUBMITTED): SELLER,
    (DOCS_SUBMITTED, UNDER_REVIEW): SELLER,
    (UNDER_REVIEW, NEEDS_INFO): STAFF,
    (UNDER_REVIEW, APPROVED): STAFF,
    (UNDER_REVIEW, REJECTED): STAFF,
    (NEEDS_INFO, UNDER_REVIEW): SELLER,
    (APPROVED, SUSPENDED): STAFF,
    (SUSPENDED, APPROVED): STAFF,
    (REJECTED, DRAFT): SELLER,
}

STAFF_ROLES_FOR_SELLER_REVIEW = (ADMIN, SUPER_ADMIN)
