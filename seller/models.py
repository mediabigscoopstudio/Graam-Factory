from django.conf import settings
from django.db import models
from django.db.models import Q

from accounts.validators import validate_e164_phone, validate_pincode

from .storage import document_upload_path, get_private_storage


class SellerCategory(models.Model):
    PENDING_DOCS = 'PENDING_DOCS'
    UNDER_REVIEW = 'UNDER_REVIEW'
    NEEDS_INFO = 'NEEDS_INFO'
    APPROVED = 'APPROVED'
    REJECTED = 'REJECTED'
    SUSPENDED = 'SUSPENDED'
    STATUS_CHOICES = [
        (PENDING_DOCS, 'Pending documents'),
        (UNDER_REVIEW, 'Under review'),
        (NEEDS_INFO, 'Needs information'),
        (APPROVED, 'Approved'),
        (REJECTED, 'Rejected'),
        (SUSPENDED, 'Suspended'),
    ]

    seller = models.ForeignKey(
        'accounts.SellerProfile',
        on_delete=models.CASCADE,
        related_name='seller_categories',
    )
    category = models.ForeignKey(
        'catalogue.Category',
        on_delete=models.PROTECT,
        related_name='seller_categories',
    )
    status = models.CharField(max_length=20, choices=STATUS_CHOICES, default=PENDING_DOCS, db_index=True)
    approved_at = models.DateTimeField(null=True, blank=True)
    approved_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name='+',
    )

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=['seller', 'category'], name='uniq_seller_category'),
        ]

    def __str__(self):
        return f'{self.seller} in {self.category} ({self.status})'


class SellerDocument(models.Model):
    UPLOADED = 'UPLOADED'
    UNDER_REVIEW = 'UNDER_REVIEW'
    APPROVED = 'APPROVED'
    REJECTED = 'REJECTED'
    EXPIRED = 'EXPIRED'
    SUPERSEDED = 'SUPERSEDED'
    STATUS_CHOICES = [
        (UPLOADED, 'Uploaded'),
        (UNDER_REVIEW, 'Under review'),
        (APPROVED, 'Approved'),
        (REJECTED, 'Rejected'),
        (EXPIRED, 'Expired'),
        (SUPERSEDED, 'Superseded'),
    ]

    seller = models.ForeignKey(
        'accounts.SellerProfile',
        on_delete=models.PROTECT,
        related_name='documents',
    )
    document_type = models.ForeignKey(
        'catalogue.DocumentType',
        on_delete=models.PROTECT,
        related_name='+',
    )
    # Null means the document applies to the whole seller, for example PAN.
    seller_category = models.ForeignKey(
        SellerCategory,
        null=True,
        blank=True,
        on_delete=models.PROTECT,
        related_name='documents',
    )
    file = models.FileField(
        storage=get_private_storage,
        upload_to=document_upload_path,
        max_length=255,
    )
    original_filename = models.CharField(max_length=200)
    content_type = models.CharField(max_length=100)
    size_bytes = models.PositiveIntegerField()
    file_sha256 = models.CharField(max_length=64)
    issued_on = models.DateField(null=True, blank=True)
    expires_on = models.DateField(null=True, blank=True)
    status = models.CharField(max_length=20, choices=STATUS_CHOICES, default=UPLOADED, db_index=True)
    is_current = models.BooleanField(default=True)
    reviewed_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name='+',
    )
    reviewed_at = models.DateTimeField(null=True, blank=True)
    reject_reason = models.TextField(blank=True)
    uploaded_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['-uploaded_at']
        constraints = [
            models.UniqueConstraint(
                fields=['seller', 'document_type', 'seller_category'],
                condition=Q(is_current=True) & Q(seller_category__isnull=False),
                name='uniq_current_doc_per_category',
            ),
            models.UniqueConstraint(
                fields=['seller', 'document_type'],
                condition=Q(is_current=True) & Q(seller_category__isnull=True),
                name='uniq_current_doc_whole_seller',
            ),
        ]

    def __str__(self):
        return f'{self.document_type.code} for {self.seller} ({self.status})'


class ShipFromAddress(models.Model):
    seller = models.ForeignKey(
        'accounts.SellerProfile',
        on_delete=models.CASCADE,
        related_name='ship_from_addresses',
    )
    label = models.CharField(max_length=80)
    contact_name = models.CharField(max_length=150)
    phone = models.CharField(max_length=16, validators=[validate_e164_phone])
    line1 = models.CharField(max_length=200)
    line2 = models.CharField(max_length=200, blank=True)
    city = models.CharField(max_length=120)
    state = models.CharField(max_length=80)
    pincode = models.CharField(max_length=6, validators=[validate_pincode])
    is_default = models.BooleanField(default=False)
    is_active = models.BooleanField(default=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=['seller'],
                condition=Q(is_default=True),
                name='one_default_ship_from_per_seller',
            ),
        ]

    def __str__(self):
        return f'{self.label} ({self.city})'


class Stock(models.Model):
    variant = models.ForeignKey(
        'catalogue.ProductVariant',
        on_delete=models.CASCADE,
        related_name='stock_levels',
    )
    ship_from = models.ForeignKey(
        ShipFromAddress,
        on_delete=models.PROTECT,
        related_name='stock_levels',
    )
    quantity_on_hand = models.PositiveIntegerField(default=0)
    quantity_reserved = models.PositiveIntegerField(default=0)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=['variant', 'ship_from'], name='uniq_stock_per_variant_location'),
            models.CheckConstraint(
                condition=Q(quantity_reserved__lte=models.F('quantity_on_hand')),
                name='stock_reserved_not_above_on_hand',
            ),
        ]

    def __str__(self):
        return f'{self.variant} at {self.ship_from}'


from django.db import transaction as _transaction          # noqa: E402
from django.db.models.signals import post_delete as _post_delete          # noqa: E402
from django.dispatch import receiver as _receiver          # noqa: E402


@_receiver(_post_delete, sender=SellerDocument)
def _remove_document_file(sender, instance, **kwargs):
    """A deleted document takes its file with it."""
    if instance.file and not getattr(instance, '_file_removal_handled', False):
        _transaction.on_commit(lambda: instance.file.delete(save=False))
