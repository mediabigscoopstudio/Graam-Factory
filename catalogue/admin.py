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
from .services import activate_product, stop_product


@admin.register(DocumentType)
class DocumentTypeAdmin(admin.ModelAdmin):
    list_display = ['code', 'label', 'has_expiry', 'is_sensitive', 'is_active']
    list_filter = ['has_expiry', 'is_sensitive', 'is_active']
    search_fields = ['code', 'label']


class CategoryDocumentRequirementInline(admin.TabularInline):
    """Read-only. Document requirements are changed in the seed or a migration, not by hand."""

    model = CategoryDocumentRequirement
    extra = 0
    can_delete = False
    fields = ['document_type', 'is_mandatory', 'applies_when', 'needs_verification', 'notes', 'sort_order']

    def get_readonly_fields(self, request, obj=None):
        return self.fields

    def has_add_permission(self, request, obj=None):
        return False

    def has_change_permission(self, request, obj=None):
        return False


@admin.register(Category)
class CategoryAdmin(admin.ModelAdmin):
    """Read-only. Categories are managed on the master dashboard, where the rules and the audit log apply."""

    list_display = ['name', 'parent', 'risk_tier', 'requires_site_visit', 'is_active', 'sort_order']
    list_filter = ['risk_tier', 'is_active']
    search_fields = ['name', 'slug']
    inlines = [CategoryDocumentRequirementInline]

    def get_readonly_fields(self, request, obj=None):
        return [f.name for f in self.model._meta.fields if f.name != 'id']

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False


class ProductVariantInline(admin.TabularInline):
    """Read-only: variants are edited by the seller only."""

    model = ProductVariant
    extra = 0
    can_delete = False

    def get_readonly_fields(self, request, obj=None):
        return [f.name for f in self.model._meta.fields]

    def has_add_permission(self, request, obj=None):
        return False

    def has_change_permission(self, request, obj=None):
        return False


class ProductImageInline(admin.TabularInline):
    """Read-only: images are managed by the seller only."""

    model = ProductImage
    extra = 0
    can_delete = False

    def get_readonly_fields(self, request, obj=None):
        return [f.name for f in self.model._meta.fields if f.name != 'id']

    def has_add_permission(self, request, obj=None):
        return False

    def has_change_permission(self, request, obj=None):
        return False


@admin.register(Product)
class ProductAdmin(admin.ModelAdmin):
    """Admins verify and show or hide products. They never edit product content.

    Allowed here: activate (paused to active) and stop (active to paused). Everything else is read-only.
    """

    list_display = ['title', 'seller', 'category', 'status', 'live_at', 'updated_at']
    list_filter = ['status', 'category']
    search_fields = ['title', 'seller__user__email']
    readonly_fields = [f.name for f in Product._meta.fields]

    def has_add_permission(self, request):
        return False

    def has_delete_permission(self, request, obj=None):
        return False
    inlines = [ProductVariantInline, ProductImageInline]
    actions = ['activate_products', 'stop_products']

    @admin.action(description='Activate selected products (paused to active)')
    def activate_products(self, request, queryset):
        self._run(request, queryset, lambda p: activate_product(p, actor=request.user, request=request), 'activated')

    @admin.action(description='Stop selected products (active to paused)')
    def stop_products(self, request, queryset):
        self._run(request, queryset, lambda p: stop_product(
            p, actor=request.user, reason='Stopped by admin pending verification.', request=request), 'stopped')

    def _run(self, request, queryset, operation, verb):
        done, refused = 0, 0
        for product in queryset:
            try:
                operation(product)
                done += 1
            except (PermissionDenied, ValidationError):
                refused += 1
        if done:
            self.message_user(request, f'{done} product(s) {verb}.', messages.SUCCESS)
        if refused:
            self.message_user(request, f'{refused} product(s) could not be {verb}.', messages.WARNING)

    def has_add_permission(self, request):
        # Products are created by sellers through the seller portal, not in admin.
        return False

    def has_delete_permission(self, request, obj=None):
        return False
