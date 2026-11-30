from django.core.exceptions import ValidationError
from django.core.validators import RegexValidator

from accounts.models import SellerProfile

from .claims import CLAIMS

VALID_ENTITY_TYPES = {code for code, _label in SellerProfile.ENTITY_TYPE_CHOICES}

validate_document_code = RegexValidator(
    r'^[A-Z][A-Z0-9_]+$',
    'Use uppercase letters, digits and underscores, starting with a letter.',
)

validate_hsn_code = RegexValidator(
    r'^[0-9]{4,8}$',
    'HSN code must be 4 to 8 digits.',
)


def validate_applies_when(value):
    """Only the `entity_type` key is supported: {"entity_type": ["SHG", ...]}."""
    if not value:
        return
    if not isinstance(value, dict):
        raise ValidationError('applies_when must be a JSON object.')
    unknown_keys = set(value) - {'entity_type'}
    if unknown_keys:
        raise ValidationError(f'Unsupported applies_when keys: {sorted(unknown_keys)}.')
    entity_types = value['entity_type']
    if not isinstance(entity_types, list) or not entity_types:
        raise ValidationError('applies_when.entity_type must be a non-empty list.')
    invalid = [item for item in entity_types if item not in VALID_ENTITY_TYPES]
    if invalid:
        raise ValidationError(f'Unknown entity types: {invalid}.')


def validate_claims(value):
    if not isinstance(value, list):
        raise ValidationError('Claims must be a list.')
    unknown = [claim for claim in value if claim not in CLAIMS]
    if unknown:
        raise ValidationError(f'Unknown claims: {unknown}.')


# --- product photos ---------------------------------------------------------------------------------------

MAX_IMAGE_BYTES = 5 * 1024 * 1024
MAX_IMAGES_PER_PRODUCT = 8
ALLOWED_IMAGE_FORMATS = {'JPEG': 'image/jpeg', 'PNG': 'image/png', 'WEBP': 'image/webp'}


def validate_product_image(file):
    """Photos must be a real JPEG, PNG or WebP of at most 5 MB. The bytes are checked, not the file name."""
    from PIL import Image, UnidentifiedImageError

    size = getattr(file, 'size', 0) or 0
    if size <= 0:
        raise ValidationError('The photo is empty.')
    if size > MAX_IMAGE_BYTES:
        raise ValidationError(f'The photo is larger than {MAX_IMAGE_BYTES // (1024 * 1024)} MB.')
    try:
        file.seek(0)
        image = Image.open(file)
        image_format = image.format
        image.verify()
    except (UnidentifiedImageError, OSError, SyntaxError, ValueError):
        raise ValidationError('That file is not a readable image. Use a JPEG, PNG or WebP photo.')
    finally:
        file.seek(0)
    if image_format not in ALLOWED_IMAGE_FORMATS:
        raise ValidationError('Photos must be JPEG, PNG or WebP.')
