from django.contrib import admin

from .models import FeeConfig, Order, SellerOrder


class ReadOnlyAdmin(admin.ModelAdmin):
    """Money records are read-only in admin. Changes go through services."""

    def get_readonly_fields(self, request, obj=None):
        return [f.name for f in self.model._meta.fields]

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False


@admin.register(FeeConfig)
class FeeConfigAdmin(ReadOnlyAdmin):
    list_display = ['effective_from', 'commission_bps', 'fee_mode', 'payout_hold_days', 'accept_within_hours']

    def has_add_permission(self, request):
        return request.user.is_superuser

    def get_readonly_fields(self, request, obj=None):
        return [] if obj is None else [f.name for f in self.model._meta.fields]


@admin.register(Order)
class OrderAdmin(ReadOnlyAdmin):
    list_display = ['number', 'status', 'total_paise', 'placed_at']
    list_filter = ['status']
    search_fields = ['number']


@admin.register(SellerOrder)
class SellerOrderAdmin(ReadOnlyAdmin):
    list_display = ['order', 'seller', 'status', 'seller_payable_paise']
    list_filter = ['status']
