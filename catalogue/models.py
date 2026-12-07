from django.core.exceptions import ValidationError
from django.core.validators import MaxValueValidator, MinValueValidator
from django.db import models
from django.db.models import F, Q

from accounts.validators import validate_pincode

from .constants import PRODUCT_STATUS_CHOICES, PRODUCT_DRAFT
from .gst import validate_gst_rate
from .validators import (
    validate_applies_when,
    validate_claims,
    validate_document_code,
    validate_hsn_code,
)


def default_mimetypes():
    return ['application/pdf', 'image/jpeg', 'image/png']


class DocumentType(models.Model):
    code = models.CharField(max_length=40, unique=True, validators=[validate_document_code])
    label = models.CharField(max_length=120)
    has_expiry = models.BooleanField(default=False)
    requires_name_match = models.BooleanField(default=False)
    is_sensitive = models.BooleanField(default=False)
    allowed_mimetypes = models.JSONField(default=default_mimetypes)
    max_size_mb = models.PositiveSmallIntegerField(
        default=5,
        validators=[MinValueValidator(1), MaxValueValidator(25)],
    )
    is_active = models.BooleanField(default=True)

    class Meta:
        ordering = ['code']

    def __str__(self):
        return self.label


class Category(models.Model):
    RISK_LOW = 'LOW'
    RISK_MEDIUM = 'MEDIUM'
    RISK_HIGH = 'HIGH'
    RISK_CHOICES = [(RISK_LOW, 'Low'), (RISK_MEDIUM, 'Medium'), (RISK_HIGH, 'High')]

    name = models.CharField(max_length=120)
    slug = models.SlugField(max_length=140, unique=True)
    parent = models.ForeignKey(
        'self',
        null=True,
        blank=True,
        on_delete=models.PROTECT,
        related_name='children',
    )
    risk_tier = models.CharField(max_length=10, choices=RISK_CHOICES, default=RISK_LOW)
    requires_site_visit = models.BooleanField(default=False)
    is_active = models.BooleanField(default=True)
    attribute_schema = models.JSONField(default=list, blank=True)
    sort_order = models.PositiveIntegerField(default=0)

    class Meta:
        ordering = ['sort_order', 'name']
        verbose_name_plural = 'categories'
        constraints = [
            models.CheckConstraint(
                condition=~Q(parent=F('id')),
                name='category_not_own_parent',
            ),
        ]

    def __str__(self):
        return self.name

    def clean(self):
        from .services import validate_category_depth

        super().clean()
        validate_category_depth(self)


class CategoryDocumentRequirement(models.Model):
    category = models.ForeignKey(Category, on_delete=models.CASCADE, related_name='requirements')
    document_type = models.ForeignKey(DocumentType, on_delete=models.PROTECT, related_name='+')
    is_mandatory = models.BooleanField(default=True)
    applies_when = models.JSONField(default=dict, blank=True, validators=[validate_applies_when])
    needs_verification = models.BooleanField(
        default=True,
        help_text='True until a CA or compliance advisor has confirmed this requirement.',
    )
    notes = models.TextField(blank=True)
    sort_order = models.PositiveIntegerField(default=0)

    class Meta:
        ordering = ['sort_order', 'pk']
        constraints = [
            models.UniqueConstraint(
                fields=['category', 'document_type'],
                name='uniq_requirement_per_category_document',
            ),
        ]

    def __str__(self):
        return f'{self.category} requires {self.document_type}'

    def applies_to(self, seller):
        """True if this requirement applies to `seller` (empty applies_when always applies)."""
        if not self.applies_when:
            return True
        allowed_entity_types = self.applies_when.get('entity_type', [])
        return seller.entity_type in allowed_entity_types


class Product(models.Model):
    seller = models.ForeignKey(
        'accounts.SellerProfile',
        on_delete=models.PROTECT,
        related_name='products',
    )
    category = models.ForeignKey(Category, on_delete=models.PROTECT, related_name='products')
    title = models.CharField(max_length=200)
    slug = models.SlugField(max_length=220)
    story = models.TextField(blank=True)
    origin_village = models.CharField(max_length=120)
    origin_district = models.CharField(max_length=120)
    origin_state = models.CharField(max_length=80)
    origin_pincode = models.CharField(max_length=6, validators=[validate_pincode])
    description = models.TextField(blank=True)
    attributes = models.JSONField(default=dict, blank=True)
    claims = models.JSONField(default=list, blank=True, validators=[validate_claims])
    status = models.CharField(
        max_length=20,
        choices=PRODUCT_STATUS_CHOICES,
        default=PRODUCT_DRAFT,
        db_index=True,
    )
    rejection_reason = models.TextField(blank=True)
    rejection_code = models.CharField(max_length=30, blank=True, help_text='Why a rejected product was rejected.')
    review_checklist = models.JSONField(
        default=dict, blank=True,
        help_text='The last review: which checks were ticked, the decision, who decided and when.')
    regulatory_details = models.TextField(
        blank=True,
        help_text='Licence number and label details for regulated items (food, cosmetics, kids). Shown to the reviewer.')
    moderated_by = models.ForeignKey(
        'accounts.User',
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name='+',
    )
    moderated_at = models.DateTimeField(null=True, blank=True)
    live_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['-created_at']
        constraints = [
            models.UniqueConstraint(fields=['seller', 'slug'], name='uniq_product_slug_per_seller'),
        ]
        indexes = [
            models.Index(fields=['seller', 'status'], name='product_seller_status_idx'),
            models.Index(fields=['category', 'status'], name='product_category_status_idx'),
        ]

    def __str__(self):
        return self.title


class ProductVariant(models.Model):
    product = models.ForeignKey(Product, on_delete=models.CASCADE, related_name='variants')
    sku = models.CharField(max_length=64, unique=True)
    label = models.CharField(max_length=120)
    price_paise = models.PositiveBigIntegerField()
    mrp_paise = models.PositiveBigIntegerField(null=True, blank=True)
    gst_rate = models.PositiveSmallIntegerField(validators=[validate_gst_rate])
    hsn_code = models.CharField(max_length=8, validators=[validate_hsn_code])
    weight_grams = models.PositiveIntegerField()
    length_mm = models.PositiveIntegerField()
    width_mm = models.PositiveIntegerField()
    height_mm = models.PositiveIntegerField()
    is_active = models.BooleanField(default=True)

    class Meta:
        ordering = ['pk']
        constraints = [
            models.CheckConstraint(condition=Q(price_paise__gt=0), name='variant_price_positive'),
            models.CheckConstraint(
                condition=Q(mrp_paise__isnull=True) | Q(mrp_paise__gte=F('price_paise')),
                name='variant_mrp_not_below_price',
            ),
            models.CheckConstraint(condition=Q(weight_grams__gt=0), name='variant_weight_positive'),
            models.CheckConstraint(
                condition=Q(length_mm__gt=0) & Q(width_mm__gt=0) & Q(height_mm__gt=0),
                name='variant_dimensions_positive',
            ),
        ]

    def __str__(self):
        return f'{self.product} - {self.label}'


class ProductImage(models.Model):
    product = models.ForeignKey(Product, on_delete=models.CASCADE, related_name='images')
    file = models.ImageField(upload_to='products/%Y/%m/')
    alt_text = models.CharField(max_length=200)
    sort_order = models.PositiveIntegerField(default=0)
    is_primary = models.BooleanField(default=False)

    class Meta:
        ordering = ['sort_order', 'pk']
        constraints = [
            models.UniqueConstraint(
                fields=['product'],
                condition=Q(is_primary=True),
                name='one_primary_image_per_product',
            ),
        ]

    def __str__(self):
        return f'Image for {self.product}'


from django.db import transaction as _transaction          # noqa: E402
from django.db.models.signals import post_delete as _post_delete          # noqa: E402
from django.dispatch import receiver as _receiver          # noqa: E402


@_receiver(_post_delete, sender=ProductImage)
def _remove_image_file(sender, instance, **kwargs):
    """A deleted photo takes its file with it."""
    if instance.file and not getattr(instance, '_file_removal_handled', False):
        _transaction.on_commit(lambda: instance.file.delete(save=False))
