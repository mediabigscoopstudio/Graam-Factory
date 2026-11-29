from django.contrib import admin

from orders.admin import ReadOnlyAdmin

from .models import LedgerPosting, Payment, Refund, SellerPayoutAccount, Transfer, WebhookEvent


@admin.register(SellerPayoutAccount)
class SellerPayoutAccountAdmin(ReadOnlyAdmin):
    list_display = ['seller', 'activation_status', 'razorpay_account_id', 'account_last4']
    list_filter = ['activation_status']


@admin.register(Payment)
class PaymentAdmin(ReadOnlyAdmin):
    list_display = ['razorpay_payment_id', 'order', 'status', 'amount_paise']
    list_filter = ['status']


@admin.register(Transfer)
class TransferAdmin(ReadOnlyAdmin):
    list_display = ['razorpay_transfer_id', 'seller_order', 'status', 'amount_paise']
    list_filter = ['status']


@admin.register(Refund)
class RefundAdmin(ReadOnlyAdmin):
    list_display = ['id', 'order', 'status', 'amount_paise']
    list_filter = ['status']


@admin.register(WebhookEvent)
class WebhookEventAdmin(ReadOnlyAdmin):
    list_display = ['event_type', 'event_id', 'status', 'received_at']
    list_filter = ['status', 'event_type']


@admin.register(LedgerPosting)
class LedgerPostingAdmin(ReadOnlyAdmin):
    list_display = ['posting_type', 'debit_account', 'credit_account', 'amount_paise', 'created_at']
    list_filter = ['posting_type']
