from django.contrib import admin, messages
from django.core.exceptions import PermissionDenied, ValidationError

from . import constants as c
from .models import (
    Category,
    CategoryDocumentRequirement,
    DocumentType,
    Product,
    ProductImage,
    ProductVariant,
)
from .services import moderate_product


@admin.register(DocumentType)
class DocumentTypeAdmin(admin.ModelAdmin):
    list_display = ['code', 'label', 'has_expiry', 'is_sensitive', 'is_active']
    list_filter = ['has_expiry', 'is_sensitive', 'is_active']
    search_fields = ['code', 'label']


class CategoryDocumentRequirementInline(admin.TabularInline):
    model = CategoryDocumentRequirement
    extra = 0
    fields = ['document_type', 'is_mandatory', 'applies_when', 'needs_verification', 'notes', 'sort_order']


@admin.register(Category)
class CategoryAdmin(admin.ModelAdmin):
    list_display = ['name', 'parent', 'risk_tier', 'requires_site_visit', 'is_active', 'sort_order']
    list_filter = ['risk_tier', 'is_active']
    search_fields = ['name', 'slug']
    prepopulated_fields = {'slug': ('name',)}
    inlines = [CategoryDocumentRequirementInline]


class ProductVariantInline(admin.TabularInline):
    model = ProductVariant
    extra = 0


class ProductImageInline(admin.TabularInline):
    model = ProductImage
    extra = 0


@admin.register(Product)
class ProductAdmin(admin.ModelAdmin):
    list_display = ['title', 'seller', 'category', 'status', 'live_at', 'updated_at']
    list_filter = ['status', 'category']
    search_fields = ['title', 'seller__user__email']
    # Status changes only through catalogue.services. The actions below call them.
    readonly_fields = ['status', 'slug', 'rejection_reason', 'moderated_by', 'moderated_at', 'live_at']
    inlines = [ProductVariantInline, ProductImageInline]
    actions = ['approve_for_listing']

    @admin.action(description='Approve selected products (moderation)')
    def approve_for_listing(self, request, queryset):
        approved, refused = 0, 0
        for product in queryset:
            try:
                moderate_product(product, actor=request.user, decision=c.PRODUCT_APPROVED, request=request)
                approved += 1
            except (PermissionDenied, ValidationError):
                refused += 1
        if approved:
            self.message_user(request, f'{approved} product(s) approved.', messages.SUCCESS)
        if refused:
            self.message_user(request, f'{refused} product(s) could not be approved.', messages.WARNING)

    def has_add_permission(self, request):
        # Products are created by sellers through the seller portal, not in admin.
        return False
