from django.contrib import admin, messages
from django.core.exceptions import PermissionDenied, ValidationError

from .models import SellerCategory, SellerDocument, ShipFromAddress, Stock
from .services import review_document, set_seller_category_status, start_document_review


@admin.register(SellerCategory)
class SellerCategoryAdmin(admin.ModelAdmin):
    list_display = ['seller', 'category', 'status', 'approved_at']
    list_filter = ['status', 'category']
    search_fields = ['seller__user__email']
    # Status changes only through seller.services. The actions below call them.
    readonly_fields = ['seller', 'category', 'status', 'approved_at', 'approved_by']
    actions = ['approve_categories', 'suspend_categories']

    def _apply(self, request, queryset, to_status):
        done, refused = 0, 0
        for seller_category in queryset:
            try:
                set_seller_category_status(seller_category, to_status, actor=request.user, request=request)
                done += 1
            except (PermissionDenied, ValidationError):
                refused += 1
        if done:
            self.message_user(request, f'{done} seller-category row(s) moved to {to_status}.', messages.SUCCESS)
        if refused:
            self.message_user(request, f'{refused} row(s) could not be moved to {to_status}.', messages.WARNING)

    @admin.action(description='Approve selected seller-categories')
    def approve_categories(self, request, queryset):
        self._apply(request, queryset, SellerCategory.APPROVED)

    @admin.action(description='Suspend selected seller-categories')
    def suspend_categories(self, request, queryset):
        self._apply(request, queryset, SellerCategory.SUSPENDED)

    def has_add_permission(self, request):
        return False


@admin.register(SellerDocument)
class SellerDocumentAdmin(admin.ModelAdmin):
    list_display = ['seller', 'document_type', 'seller_category', 'status', 'expires_on', 'is_current']
    list_filter = ['status', 'is_current', 'document_type']
    search_fields = ['seller__user__email']
    # No file link here. Previewing goes through the permission-checked view in Phase 2.
    # Status changes go through seller.services.review_document.
    readonly_fields = [
        'seller',
        'document_type',
        'seller_category',
        'original_filename',
        'content_type',
        'size_bytes',
        'file_sha256',
        'issued_on',
        'expires_on',
        'status',
        'is_current',
        'reviewed_by',
        'reviewed_at',
        'reject_reason',
        'uploaded_at',
    ]
    fields = readonly_fields
    actions = ['start_review', 'approve_documents']

    @admin.action(description='Start review of selected documents')
    def start_review(self, request, queryset):
        started, refused = 0, 0
        for document in queryset:
            try:
                start_document_review(document, actor=request.user, request=request)
                started += 1
            except (PermissionDenied, ValidationError):
                refused += 1
        if started:
            self.message_user(request, f'{started} document(s) moved to review.', messages.SUCCESS)
        if refused:
            self.message_user(request, f'{refused} document(s) could not be picked up.', messages.WARNING)

    @admin.action(description='Approve selected documents')
    def approve_documents(self, request, queryset):
        approved, refused = 0, 0
        for document in queryset:
            try:
                review_document(document, actor=request.user, decision=SellerDocument.APPROVED, request=request)
                approved += 1
            except (PermissionDenied, ValidationError):
                refused += 1
        if approved:
            self.message_user(request, f'{approved} document(s) approved.', messages.SUCCESS)
        if refused:
            self.message_user(request, f'{refused} document(s) could not be approved.', messages.WARNING)

    def has_add_permission(self, request):
        return False

    def has_delete_permission(self, request, obj=None):
        return False


@admin.register(ShipFromAddress)
class ShipFromAddressAdmin(admin.ModelAdmin):
    list_display = ['label', 'seller', 'city', 'state', 'pincode', 'is_default', 'is_active']
    list_filter = ['is_default', 'is_active', 'state']
    search_fields = ['label', 'seller__user__email', 'city']


@admin.register(Stock)
class StockAdmin(admin.ModelAdmin):
    list_display = ['variant', 'ship_from', 'quantity_on_hand', 'quantity_reserved', 'updated_at']
    search_fields = ['variant__sku', 'ship_from__label']
