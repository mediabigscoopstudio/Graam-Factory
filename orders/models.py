import secrets
import uuid

from django.conf import settings
from django.core.validators import MaxValueValidator, MinValueValidator
from django.db import models
from django.db.models import F, Q
from django.utils import timezone

from accounts.validators import validate_e164_phone
from audit.models import APPEND_ONLY_MESSAGE, AppendOnlyError

class FeeConfigMissing(LookupError):
    """No FeeConfig row is in force. The data migration seeds one; add a row before going live."""


DEFAULT_FEE_CONFIG = {
    'commission_bps': 500,
    'fee_mode': 'SELLER_COMMISSION',
    'payout_hold_days': 2,
    'accept_within_hours': 48,
    'return_window_days': 7,
    'refund_confirm_threshold_paise': 500000,
}


class FeeConfig(models.Model):
    """Fee and timing rules. Rows are never edited: a new row takes effect from its date."""

    SELLER_COMMISSION = 'SELLER_COMMISSION'
    BUYER_FEE = 'BUYER_FEE'
    FEE_MODE_CHOICES = [
        (SELLER_COMMISSION, 'Seller pays commission'),
        (BUYER_FEE, 'Buyer pays commission'),
    ]

    effective_from = models.DateTimeField(unique=True)
    commission_bps = models.PositiveSmallIntegerField(
        default=500, validators=[MinValueValidator(0), MaxValueValidator(3000)],
        help_text='Commission in basis points. 500 = 5%.',
    )
    fee_mode = models.CharField(max_length=20, choices=FEE_MODE_CHOICES, default=SELLER_COMMISSION)
    payout_hold_days = models.PositiveSmallIntegerField(default=2)
    accept_within_hours = models.PositiveSmallIntegerField(default=48)
    return_window_days = models.PositiveSmallIntegerField(
        default=7, help_text='Days after delivery during which a customer can open a return.')
    refund_confirm_threshold_paise = models.PositiveBigIntegerField(default=500000)
    note = models.TextField(blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['-effective_from']
        constraints = [
            models.CheckConstraint(condition=Q(commission_bps__lte=3000), name='fee_config_commission_max'),
        ]

    def __str__(self):
        return f'FeeConfig from {self.effective_from:%Y-%m-%d %H:%M} ({self.commission_bps} bps, {self.fee_mode})'

    @classmethod
    def current(cls, at=None, *, allow_default=False):
        """The row in force at `at`.

        With no row in force, raises FeeConfigMissing. `allow_default=True` returns an unsaved row with
        the defaults. That is for tests only; production code never passes it.
        """
        at = at or timezone.now()
        row = cls.objects.filter(effective_from__lte=at).order_by('-effective_from').first()
        if row is None:
            if allow_default:
                return cls(effective_from=at, **DEFAULT_FEE_CONFIG)
            raise FeeConfigMissing('No fee configuration is in force. Add a FeeConfig row.')
        return row

    def save(self, *args, **kwargs):
        if not self._state.adding:
            raise AppendOnlyError('FeeConfig rows are never edited. Create a new row instead.')
        super().save(*args, **kwargs)

    def delete(self, *args, **kwargs):
        raise AppendOnlyError('FeeConfig rows are never deleted.')


def generate_order_number(now=None):
    now = now or timezone.now()
    while True:
        candidate = f'GF-{now:%y%m%d}-{secrets.token_hex(3).upper()}'
        if not Order.objects.filter(number=candidate).exists():
            return candidate


class Order(models.Model):
    PENDING_PAYMENT = 'PENDING_PAYMENT'
    PAID = 'PAID'
    CANCELLED = 'CANCELLED'
    EXPIRED = 'EXPIRED'
    STATUS_CHOICES = [
        (PENDING_PAYMENT, 'Awaiting payment'),
        (PAID, 'Paid'),
        (CANCELLED, 'Cancelled'),
        (EXPIRED, 'Expired'),
    ]

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    number = models.CharField(max_length=20, unique=True, editable=False)
    customer = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name='orders')
    contact_phone = models.CharField(max_length=16, validators=[validate_e164_phone])
    whatsapp_phone = models.CharField(max_length=16, blank=True, validators=[validate_e164_phone])
    shipping_address = models.JSONField(default=dict)
    status = models.CharField(max_length=20, choices=STATUS_CHOICES, default=PENDING_PAYMENT, db_index=True)

    subtotal_paise = models.PositiveBigIntegerField()
    seller_discount_paise = models.PositiveBigIntegerField(default=0)
    platform_discount_paise = models.PositiveBigIntegerField(default=0)
    buyer_fee_paise = models.PositiveBigIntegerField(default=0)
    shipping_paise = models.PositiveBigIntegerField(default=0)
    total_paise = models.PositiveBigIntegerField(help_text='What the customer pays.')

    fee_mode = models.CharField(max_length=20, choices=FeeConfig.FEE_MODE_CHOICES)
    commission_bps = models.PositiveSmallIntegerField()

    client_token = models.CharField(max_length=64, help_text='Sent by the client once per checkout attempt.')
    razorpay_order_id = models.CharField(max_length=64, unique=True, null=True, blank=True)
    expires_at = models.DateTimeField()
    placed_at = models.DateTimeField(auto_now_add=True)
    paid_at = models.DateTimeField(null=True, blank=True)
    cancelled_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ['-placed_at']
        constraints = [
            models.CheckConstraint(
                condition=Q(total_paise=F('subtotal_paise') - F('seller_discount_paise')
                            - F('platform_discount_paise') + F('buyer_fee_paise') + F('shipping_paise')),
                name='order_total_matches_parts',
            ),
            models.CheckConstraint(
                condition=Q(seller_discount_paise__lte=F('subtotal_paise')) & Q(platform_discount_paise__lte=F('subtotal_paise')),
                name='order_discounts_within_subtotal',
            ),
            models.UniqueConstraint(fields=['customer', 'client_token'], name='uniq_order_client_token_per_customer'),
        ]

    def __str__(self):
        return self.number


class SellerOrder(models.Model):
    PLACED = 'PLACED'
    PAID = 'PAID'
    ACCEPTED = 'ACCEPTED'
    PACKED = 'PACKED'
    DISPATCHED = 'DISPATCHED'
    DELIVERED = 'DELIVERED'
    CANCELLED = 'CANCELLED'
    STATUS_CHOICES = [
        (PLACED, 'Placed'),
        (PAID, 'Paid'),
        (ACCEPTED, 'Accepted'),
        (PACKED, 'Packed'),
        (DISPATCHED, 'Dispatched'),
        (DELIVERED, 'Delivered'),
        (CANCELLED, 'Cancelled'),
    ]
    CANCELLED_BY_CHOICES = [
        ('SELLER', 'Seller'),
        ('CUSTOMER', 'Customer'),
        ('MASTER', 'Master'),
        ('SYSTEM', 'System'),
    ]

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    order = models.ForeignKey(Order, on_delete=models.PROTECT, related_name='seller_orders')
    seller = models.ForeignKey('accounts.SellerProfile', on_delete=models.PROTECT, related_name='seller_orders')
    status = models.CharField(max_length=20, choices=STATUS_CHOICES, default=PLACED, db_index=True)

    items_paise = models.PositiveBigIntegerField()
    seller_discount_paise = models.PositiveBigIntegerField(default=0)
    platform_discount_paise = models.PositiveBigIntegerField(default=0)
    base_paise = models.PositiveBigIntegerField(help_text='Items minus seller-funded discounts.')
    commission_paise = models.PositiveBigIntegerField()
    seller_payable_paise = models.PositiveBigIntegerField(help_text='The Route transfer amount.')

    ship_from = models.ForeignKey('seller.ShipFromAddress', on_delete=models.PROTECT, related_name='seller_orders')
    accept_by = models.DateTimeField(null=True, blank=True)
    accepted_at = models.DateTimeField(null=True, blank=True)
    packed_at = models.DateTimeField(null=True, blank=True)
    dispatched_at = models.DateTimeField(null=True, blank=True)
    delivered_at = models.DateTimeField(null=True, blank=True)
    cancelled_at = models.DateTimeField(null=True, blank=True)
    cancel_reason = models.TextField(blank=True)
    cancelled_by = models.CharField(max_length=10, choices=CANCELLED_BY_CHOICES, blank=True)
    cancel_in_progress = models.BooleanField(
        default=False,
        help_text='Set when a cancellation starts. Accept, pack, dispatch and deliver refuse the order until it finishes.')
    cancel_started_at = models.DateTimeField(
        null=True, blank=True, help_text='When the cancellation was claimed. A claim left standing is resumed by a scheduled job.')
    return_window_days = models.PositiveIntegerField(
        null=True, blank=True, help_text='The return window in force when this order was delivered. Later fee changes do not move it.')

    class Meta:
        ordering = ['order', 'seller_id']
        constraints = [
            models.UniqueConstraint(fields=['order', 'seller'], name='uniq_seller_order_per_order'),
            models.CheckConstraint(
                condition=Q(base_paise=F('items_paise') - F('seller_discount_paise')),
                name='seller_order_base_matches_items',
            ),
            models.CheckConstraint(
                condition=Q(items_paise__gte=F('seller_discount_paise') + F('platform_discount_paise')),
                name='seller_order_discounts_within_items',
            ),
            models.CheckConstraint(
                condition=Q(commission_paise__lte=F('base_paise')),
                name='seller_order_commission_within_base',
            ),
        ]

    def __str__(self):
        return f'{self.order.number} / {self.seller}'


class OrderItem(models.Model):
    """One line of a seller's part of an order. The snapshot fields never change after creation."""

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    seller_order = models.ForeignKey(SellerOrder, on_delete=models.PROTECT, related_name='items')
    variant = models.ForeignKey('catalogue.ProductVariant', on_delete=models.PROTECT, related_name='order_items')
    product_title = models.CharField(max_length=200)
    variant_label = models.CharField(max_length=120)
    sku = models.CharField(max_length=64)
    hsn_code = models.CharField(max_length=8)
    gst_rate = models.PositiveSmallIntegerField()
    unit_price_paise = models.PositiveBigIntegerField()
    quantity = models.PositiveIntegerField()
    line_total_paise = models.PositiveBigIntegerField(help_text='What the customer pays for this line.')
    seller_discount_paise = models.PositiveBigIntegerField(default=0)
    platform_discount_paise = models.PositiveBigIntegerField(default=0)
    discount_note = models.CharField(max_length=200, blank=True)
    # The line's share of the money split, fixed at creation. Refunds reverse these shares.
    commission_paise = models.PositiveBigIntegerField(default=0)
    payable_paise = models.PositiveBigIntegerField(default=0, help_text="The line's share of the seller payable.")
    # Cumulative reversals for this line, updated by refunds.
    reversed_payable_paise = models.PositiveBigIntegerField(default=0)
    reversed_commission_paise = models.PositiveBigIntegerField(default=0)
    reversed_discount_paise = models.PositiveBigIntegerField(default=0)
    refunded_paise = models.PositiveBigIntegerField(default=0)
    refunded_quantity = models.PositiveIntegerField(default=0)
    restocked_quantity = models.PositiveIntegerField(default=0, help_text='Units put back on the shelf by a cancellation.')

    class Meta:
        ordering = ['pk']
        constraints = [
            models.CheckConstraint(condition=Q(quantity__gt=0), name='order_item_quantity_positive'),
            models.CheckConstraint(
                condition=Q(line_total_paise=F('unit_price_paise') * F('quantity') - F('seller_discount_paise')
                            - F('platform_discount_paise')),
                name='order_item_line_total_matches',
            ),
            models.CheckConstraint(
                condition=Q(reversed_payable_paise__lte=F('payable_paise'))
                & Q(reversed_commission_paise__lte=F('commission_paise'))
                & Q(reversed_discount_paise__lte=F('platform_discount_paise'))
                & Q(refunded_paise__lte=F('line_total_paise'))
                & Q(refunded_quantity__lte=F('quantity'))
                & Q(restocked_quantity__lte=F('quantity')),
                name='order_item_reversals_within_shares',
            ),
        ]

    def __str__(self):
        return f'{self.product_title} x{self.quantity}'


class Shipment(models.Model):
    CREATED = 'CREATED'
    IN_TRANSIT = 'IN_TRANSIT'
    OUT_FOR_DELIVERY = 'OUT_FOR_DELIVERY'
    DELIVERED = 'DELIVERED'
    FAILED = 'FAILED'
    RETURNED = 'RETURNED'
    STATUS_CHOICES = [
        (CREATED, 'Created'),
        (IN_TRANSIT, 'In transit'),
        (OUT_FOR_DELIVERY, 'Out for delivery'),
        (DELIVERED, 'Delivered'),
        (FAILED, 'Delivery failed'),
        (RETURNED, 'Returned to seller'),
    ]

    seller_order = models.ForeignKey(SellerOrder, on_delete=models.PROTECT, related_name='shipments')
    carrier_name = models.CharField(max_length=80)
    tracking_number = models.CharField(max_length=80)
    tracking_url = models.URLField(blank=True)
    status = models.CharField(max_length=20, choices=STATUS_CHOICES, default=CREATED)
    shipped_at = models.DateTimeField(null=True, blank=True)
    delivered_at = models.DateTimeField(null=True, blank=True)
    entered_by = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True,
                                   on_delete=models.SET_NULL, related_name='+')

    def __str__(self):
        return f'{self.carrier_name} {self.tracking_number}'


class ReturnRequest(models.Model):
    REASON_CODES = [
        ('DAMAGED', 'Damaged'),
        ('WRONG_ITEM', 'Wrong item'),
        ('NOT_AS_DESCRIBED', 'Not as described'),
        ('MISSING_ITEM', 'Missing item'),
        ('QUALITY_ISSUE', 'Quality issue'),
        ('LATE_OR_NOT_DELIVERED', 'Late or not delivered'),
        ('OTHER', 'Other'),
    ]
    REQUESTED = 'REQUESTED'
    CHECK_IN_PROGRESS = 'CHECK_IN_PROGRESS'
    APPROVED = 'APPROVED'
    REJECTED = 'REJECTED'
    REFUNDED = 'REFUNDED'
    STATUS_CHOICES = [
        (REQUESTED, 'Requested'),
        (CHECK_IN_PROGRESS, 'Check in progress'),
        (APPROVED, 'Approved'),
        (REJECTED, 'Rejected'),
        (REFUNDED, 'Refunded'),
    ]

    seller_order = models.ForeignKey(SellerOrder, on_delete=models.PROTECT, related_name='return_requests')
    requested_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name='+')
    reason_code = models.CharField(max_length=30, choices=REASON_CODES)
    customer_note = models.TextField(blank=True)
    requested_items = models.JSONField(default=list, help_text='What the customer asked to return.')
    approved_items = models.JSONField(default=list, help_text='What staff approved. Empty until a decision.')
    status = models.CharField(max_length=20, choices=STATUS_CHOICES, default=REQUESTED, db_index=True)
    decision_note = models.TextField(blank=True)
    decided_by = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True,
                                   on_delete=models.SET_NULL, related_name='+')
    decided_at = models.DateTimeField(null=True, blank=True)
    approved_amount_paise = models.PositiveBigIntegerField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    # A return is open until it is rejected or refunded. APPROVED counts: the refund is still to happen.
    OPEN_STATUSES = (REQUESTED, CHECK_IN_PROGRESS, APPROVED)
    # Staff can still check, approve or reject a return in these statuses.
    DECIDABLE_STATUSES = (REQUESTED, CHECK_IN_PROGRESS)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=['seller_order'],
                condition=Q(status__in=['REQUESTED', 'CHECK_IN_PROGRESS', 'APPROVED']),
                name='one_open_return_per_seller_order',
            ),
        ]

    def __str__(self):
        return f'Return {self.pk} for {self.seller_order}'


class ReturnCheck(models.Model):
    """A note added while a return is checked. Append-only."""

    return_request = models.ForeignKey(ReturnRequest, on_delete=models.PROTECT, related_name='checks')
    checked_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name='+')
    note = models.TextField()
    created_at = models.DateTimeField(auto_now_add=True)

    def save(self, *args, **kwargs):
        if not self._state.adding:
            raise AppendOnlyError(APPEND_ONLY_MESSAGE)
        super().save(*args, **kwargs)

    def delete(self, *args, **kwargs):
        raise AppendOnlyError(APPEND_ONLY_MESSAGE)
