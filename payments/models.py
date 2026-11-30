import uuid

from django.conf import settings
from django.db import models
from django.db.models import Q

from audit.models import APPEND_ONLY_MESSAGE, AppendOnlyError


class SellerPayoutAccount(models.Model):
    """A seller's Razorpay linked account. Only Razorpay ids and a masked label are stored."""

    NOT_CREATED = 'NOT_CREATED'
    REQUESTED = 'REQUESTED'
    UNDER_REVIEW = 'UNDER_REVIEW'
    NEEDS_CLARIFICATION = 'NEEDS_CLARIFICATION'
    ACTIVATED = 'ACTIVATED'
    SUSPENDED = 'SUSPENDED'
    ACTIVATION_CHOICES = [
        (NOT_CREATED, 'Not created'),
        (REQUESTED, 'Requested'),
        (UNDER_REVIEW, 'Under review'),
        (NEEDS_CLARIFICATION, 'Needs clarification'),
        (ACTIVATED, 'Activated'),
        (SUSPENDED, 'Suspended'),
    ]
    METHOD_CHOICES = [('BANK', 'Bank'), ('UPI', 'UPI')]

    seller = models.OneToOneField('accounts.SellerProfile', on_delete=models.PROTECT, related_name='payout_account')
    razorpay_account_id = models.CharField(max_length=64, unique=True, null=True, blank=True)
    activation_status = models.CharField(max_length=24, choices=ACTIVATION_CHOICES, default=NOT_CREATED, db_index=True)
    beneficiary_name = models.CharField(max_length=150, blank=True)
    account_last4 = models.CharField(max_length=4, blank=True)
    settlement_method = models.CharField(max_length=4, choices=METHOD_CHOICES, blank=True)
    needs_clarification_reason = models.TextField(blank=True)
    activated_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    def __str__(self):
        return f'Payout account for {self.seller} ({self.activation_status})'


class Payment(models.Model):
    PENDING = 'PENDING'
    CAPTURED = 'CAPTURED'
    FAILED = 'FAILED'
    STATUS_CHOICES = [(PENDING, 'Pending'), (CAPTURED, 'Captured'), (FAILED, 'Failed')]

    order = models.ForeignKey('orders.Order', on_delete=models.PROTECT, related_name='payments')
    razorpay_order_id = models.CharField(max_length=64)
    razorpay_payment_id = models.CharField(max_length=64, unique=True, null=True, blank=True)
    status = models.CharField(max_length=10, choices=STATUS_CHOICES, default=PENDING, db_index=True)
    amount_paise = models.PositiveBigIntegerField()
    idempotency_key = models.CharField(max_length=64, unique=True, null=True, blank=True,
                                       help_text='Stored before the Razorpay call, so a retry never creates a second order.')
    method = models.CharField(max_length=20, blank=True)
    failure_code = models.CharField(max_length=60, blank=True)
    failure_description = models.CharField(max_length=300, blank=True)
    captured_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    def __str__(self):
        return f'Payment {self.razorpay_payment_id or self.razorpay_order_id} ({self.status})'


class Transfer(models.Model):
    """One seller's Route transfer for one seller order. Statuses mirror Razorpay's raw values."""

    CREATED = 'CREATED'
    ON_HOLD = 'ON_HOLD'
    RELEASED = 'RELEASED'
    PROCESSED = 'PROCESSED'
    FAILED = 'FAILED'
    PARTIALLY_REVERSED = 'PARTIALLY_REVERSED'
    REVERSED = 'REVERSED'
    STATUS_CHOICES = [
        (CREATED, 'Created'),
        (ON_HOLD, 'On hold'),
        (RELEASED, 'Released'),
        (PROCESSED, 'Processed'),
        (FAILED, 'Failed'),
        (PARTIALLY_REVERSED, 'Partially reversed'),
        (REVERSED, 'Reversed'),
    ]

    seller_order = models.OneToOneField('orders.SellerOrder', on_delete=models.PROTECT, related_name='transfer')
    payout_account = models.ForeignKey(SellerPayoutAccount, on_delete=models.PROTECT, related_name='transfers')
    razorpay_transfer_id = models.CharField(max_length=64, unique=True, null=True, blank=True)
    amount_paise = models.PositiveBigIntegerField()
    status = models.CharField(max_length=20, choices=STATUS_CHOICES, default=CREATED, db_index=True)
    rzp_status = models.CharField(max_length=40, blank=True)
    rzp_settlement_status = models.CharField(max_length=40, blank=True)
    amount_reversed_paise = models.PositiveBigIntegerField(default=0)
    release_after = models.DateTimeField(null=True, blank=True)
    released_at = models.DateTimeField(null=True, blank=True)
    failure_reason = models.TextField(blank=True)

    class Meta:
        constraints = [
            models.CheckConstraint(condition=Q(amount_reversed_paise__lte=models.F('amount_paise')),
                                   name='transfer_reversed_within_amount'),
        ]

    def __str__(self):
        return f'Transfer {self.razorpay_transfer_id or "(not yet created)"} ({self.status})'


class Refund(models.Model):
    PENDING_APPROVAL = 'PENDING_APPROVAL'
    APPROVED = 'APPROVED'
    PROCESSING = 'PROCESSING'
    PROCESSED = 'PROCESSED'
    FAILED = 'FAILED'
    STATUS_CHOICES = [
        (PENDING_APPROVAL, 'Pending approval'),
        (APPROVED, 'Approved'),
        (PROCESSING, 'Processing'),
        (PROCESSED, 'Processed'),
        (FAILED, 'Failed'),
    ]

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    order = models.ForeignKey('orders.Order', on_delete=models.PROTECT, related_name='refunds')
    payment = models.ForeignKey(Payment, on_delete=models.PROTECT, related_name='refunds')
    return_request = models.ForeignKey('orders.ReturnRequest', null=True, blank=True,
                                       on_delete=models.PROTECT, related_name='refunds')
    amount_paise = models.PositiveBigIntegerField()
    reason_code = models.CharField(max_length=30)
    note = models.TextField(blank=True)
    status = models.CharField(max_length=20, choices=STATUS_CHOICES, default=PENDING_APPROVAL, db_index=True)
    idempotency_key = models.CharField(max_length=80, unique=True, null=True, blank=True,
                                       help_text='Set by rules that refund on their own (a cancellation), so a retry reuses the refund.')
    razorpay_refund_id = models.CharField(max_length=64, unique=True, null=True, blank=True)
    rzp_status = models.CharField(max_length=40, blank=True)
    reverse_transfer_paise = models.PositiveBigIntegerField(default=0)
    unallocated = models.BooleanField(default=False, help_text='A payment with no order lines (late or mismatched).')
    # Progress of the Razorpay calls: {'reversal:<seller_order_id>': <id>, 'refund': <id>}. Resumable.
    progress = models.JSONField(default=dict, blank=True)
    last_error = models.TextField(blank=True)
    ledger_posted = models.BooleanField(default=False)
    initiated_by = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True,
                                     on_delete=models.PROTECT, related_name='+')
    approved_by = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True,
                                    on_delete=models.SET_NULL, related_name='+')
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=['order'], condition=Q(status='PROCESSING'),
                                    name='one_processing_refund_per_order'),
        ]

    def __str__(self):
        return f'Refund {self.amount_paise} paise on {self.order.number}'


class RefundLine(models.Model):
    """One order line in a refund, with the quantity and the amount the line gives back."""

    refund = models.ForeignKey(Refund, on_delete=models.PROTECT, related_name='lines')
    order_item = models.ForeignKey('orders.OrderItem', on_delete=models.PROTECT, related_name='refund_lines')
    quantity = models.PositiveIntegerField()
    amount_paise = models.PositiveBigIntegerField()
    seller_reversal_paise = models.PositiveBigIntegerField(default=0)
    commission_reversal_paise = models.PositiveBigIntegerField(default=0)
    discount_reversal_paise = models.PositiveBigIntegerField(default=0)

    class Meta:
        constraints = [
            models.CheckConstraint(condition=Q(quantity__gt=0), name='refund_line_quantity_positive'),
        ]

    def __str__(self):
        return f'{self.quantity} x {self.order_item} for {self.refund_id}'


class WebhookEvent(models.Model):
    RECEIVED = 'RECEIVED'
    PROCESSED = 'PROCESSED'
    IGNORED = 'IGNORED'
    FAILED = 'FAILED'
    NEEDS_REVIEW = 'NEEDS_REVIEW'
    STATUS_CHOICES = [
        (RECEIVED, 'Received'), (PROCESSED, 'Processed'), (IGNORED, 'Ignored'), (FAILED, 'Failed'),
        (NEEDS_REVIEW, 'Needs review: a payment that needs a person to decide'),
    ]

    source = models.CharField(max_length=20, default='RAZORPAY')
    event_id = models.CharField(max_length=128)
    event_type = models.CharField(max_length=80)
    payload = models.JSONField(default=dict)
    received_at = models.DateTimeField(auto_now_add=True)
    processed_at = models.DateTimeField(null=True, blank=True)
    status = models.CharField(max_length=20, choices=STATUS_CHOICES, default=RECEIVED, db_index=True)
    error = models.TextField(blank=True)
    attempts = models.PositiveIntegerField(default=0)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=['source', 'event_id'], name='uniq_webhook_event_per_source'),
        ]

    def __str__(self):
        return f'{self.source} {self.event_type} {self.event_id}'


class LedgerPosting(models.Model):
    """One debit and one credit of the same amount. Append-only, like the audit log.

    Postings for one business event share a group_id and are written in one transaction.
    """

    group_id = models.UUIDField(db_index=True)
    order = models.ForeignKey('orders.Order', on_delete=models.PROTECT, related_name='ledger_postings')
    seller_order = models.ForeignKey('orders.SellerOrder', null=True, blank=True,
                                     on_delete=models.PROTECT, related_name='ledger_postings')
    debit_account = models.CharField(max_length=30)
    credit_account = models.CharField(max_length=30)
    amount_paise = models.PositiveBigIntegerField()
    posting_type = models.CharField(max_length=30)
    ref_type = models.CharField(max_length=30, blank=True)
    ref_id = models.CharField(max_length=64, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['created_at', 'pk']
        indexes = [models.Index(fields=['order', 'posting_type'], name='ledger_order_type_idx')]
        constraints = [
            models.CheckConstraint(condition=Q(amount_paise__gt=0), name='ledger_amount_positive'),
        ]

    def save(self, *args, **kwargs):
        if not self._state.adding:
            raise AppendOnlyError(APPEND_ONLY_MESSAGE)
        super().save(*args, **kwargs)

    def delete(self, *args, **kwargs):
        raise AppendOnlyError(APPEND_ONLY_MESSAGE)

    def __str__(self):
        return f'{self.posting_type}: {self.debit_account} -> {self.credit_account} {self.amount_paise}'
