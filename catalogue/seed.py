"""Starter catalogue data. Every requirement is a placeholder until a CA or compliance advisor confirms it."""
from django.utils.text import slugify

from accounts.models import SellerProfile

from .models import Category, CategoryDocumentRequirement, DocumentType

PLACEHOLDER_NOTE = 'Placeholder requirement. Confirm with a CA or compliance advisor before launch.'

# code, label, has_expiry, requires_name_match, is_sensitive, allowed_mimetypes
DOCUMENT_TYPES = [
    ('PAN', 'PAN card', False, False, False, None),
    ('AADHAAR_EKYC_REF', 'Aadhaar eKYC reference', False, False, True, []),
    ('BANK_PROOF', 'Bank proof', False, True, False, None),
    ('ADDRESS_PROOF', 'Address proof', False, False, False, None),
    ('GST_CERT', 'GST registration certificate', False, False, False, None),
    ('FSSAI_LICENCE', 'FSSAI licence', True, False, False, None),
    ('SHG_REGISTRATION', 'SHG registration', False, False, False, None),
    ('GROUP_RESOLUTION', 'Group resolution', False, False, False, None),
    ('GI_CERT', 'Geographical Indication certificate', False, False, False, None),
    ('ORGANIC_CERT', 'Organic certification', True, False, False, None),
    ('COSMETIC_LICENCE', 'Cosmetic licence', True, False, False, None),
    ('BIS_CERT', 'BIS certification', False, False, False, None),
    ('IEC', 'Import Export Code', False, False, False, None),
    ('UDYAM', 'Udyam registration', False, False, False, None),
    ('LAB_TEST_REPORT', 'Lab test report', False, False, False, None),
]

# name, parent name (or None), risk tier, requires_site_visit, sort_order
CATEGORIES = [
    ('Food', None, 'MEDIUM', False, 10),
    ('Pickles and Preserves', 'Food', 'MEDIUM', False, 11),
    ('Spices and Grains', 'Food', 'MEDIUM', False, 12),
    ('Handloom and Textiles', None, 'LOW', False, 20),
    ('Handicrafts', None, 'LOW', False, 30),
    ('Personal Care', None, 'HIGH', False, 40),
    ('Home and Kitchen', None, 'LOW', False, 50),
    ('Kids', None, 'MEDIUM', False, 60),
]

# (category name, document code, is_mandatory, applies_when)
REQUIREMENTS_BY_CATEGORY = [
    ('Food', 'FSSAI_LICENCE', True, {}),
    ('Food', 'LAB_TEST_REPORT', False, {}),
    ('Pickles and Preserves', 'FSSAI_LICENCE', True, {}),
    ('Pickles and Preserves', 'LAB_TEST_REPORT', False, {}),
    ('Spices and Grains', 'FSSAI_LICENCE', True, {}),
    ('Spices and Grains', 'LAB_TEST_REPORT', False, {}),
    ('Handloom and Textiles', 'GI_CERT', False, {}),
    ('Handicrafts', 'GI_CERT', False, {}),
    ('Personal Care', 'COSMETIC_LICENCE', True, {}),
    ('Kids', 'BIS_CERT', True, {}),
]

SHG_ENTITY = SellerProfile.ENTITY_SHG
SHG_DOCUMENTS = ['SHG_REGISTRATION', 'GROUP_RESOLUTION']


def _upsert(model, lookup, defaults):
    """Create, or update only the fields that differ. Returns 'created', 'updated' or 'unchanged'."""
    instance = model.objects.filter(**lookup).first()
    if instance is None:
        model.objects.create(**lookup, **defaults)
        return 'created'
    changed = False
    for field, value in defaults.items():
        if getattr(instance, field) != value:
            setattr(instance, field, value)
            changed = True
    if changed:
        instance.save()
        return 'updated'
    return 'unchanged'


def _tally(counts, outcome):
    counts[outcome] = counts.get(outcome, 0) + 1


def seed_catalogue():
    """Idempotent. Returns a dict of counts per model and outcome."""
    counts = {}

    for code, label, has_expiry, name_match, sensitive, mimetypes in DOCUMENT_TYPES:
        defaults = {
            'label': label,
            'has_expiry': has_expiry,
            'requires_name_match': name_match,
            'is_sensitive': sensitive,
        }
        if mimetypes is not None:
            defaults['allowed_mimetypes'] = mimetypes
        _tally(counts, ('DocumentType', _upsert(DocumentType, {'code': code}, defaults)))

    categories = {}
    for name, parent_name, risk_tier, site_visit, sort_order in CATEGORIES:
        parent = categories.get(parent_name) if parent_name else None
        slug = slugify(name)
        defaults = {
            'name': name,
            'parent': parent,
            'risk_tier': risk_tier,
            'requires_site_visit': site_visit,
            'sort_order': sort_order,
        }
        outcome = _upsert(Category, {'slug': slug}, defaults)
        _tally(counts, ('Category', outcome))
        categories[name] = Category.objects.get(slug=slug)

    requirement_specs = list(REQUIREMENTS_BY_CATEGORY)
    # Food rules also apply to its sub-categories, since a product in
    # "Pickles and Preserves" is still food.
    requirement_specs += [
        ('Pickles and Preserves', code, mandatory, applies)
        for (cat, code, mandatory, applies) in REQUIREMENTS_BY_CATEGORY
        if cat == 'Food'
    ]
    # SHG documents apply in every category, including sub-categories.
    for name in categories:
        for code in SHG_DOCUMENTS:
            requirement_specs.append((name, code, True, {'entity_type': [SHG_ENTITY]}))

    seen = set()
    for sort_order, (category_name, code, mandatory, applies_when) in enumerate(requirement_specs):
        key = (category_name, code)
        if key in seen:
            continue
        seen.add(key)
        document_type = DocumentType.objects.get(code=code)
        outcome = _upsert(
            CategoryDocumentRequirement,
            {'category': categories[category_name], 'document_type': document_type},
            {
                'is_mandatory': mandatory,
                'applies_when': applies_when,
                'needs_verification': True,
                'notes': PLACEHOLDER_NOTE,
                'sort_order': sort_order,
            },
        )
        _tally(counts, ('CategoryDocumentRequirement', outcome))

    return counts
