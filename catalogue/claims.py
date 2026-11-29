"""Product claims and the seller document each one needs.

A value of None means no document is required (moderation reviews the story).
A document type code means the seller must hold a current, APPROVED, unexpired
SellerDocument of that type before the claim is allowed.
"""

CLAIMS = {
    'HANDMADE': None,
    'ORGANIC': 'ORGANIC_CERT',
    'GI_TAGGED': 'GI_CERT',
}
