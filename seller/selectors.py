"""Read-only helpers for the seller screens. Every query is scoped to one seller."""
from audit.models import AuditLog
from catalogue.models import Category, Product
from seller.models import SellerCategory


def visible_categories():
    """Categories a seller may apply for: shown, and under a shown parent."""
    return Category.objects.filter(is_active=True).exclude(parent__is_active=False).select_related('parent') \
        .order_by('parent__sort_order', 'parent__name', 'sort_order', 'name')


def open_categories(seller):
    """Visible categories this seller has not applied for yet."""
    return visible_categories().exclude(seller_categories__seller=seller)


def product_categories(seller):
    """Categories this seller can put a product in: applied for (not rejected or suspended) and still shown."""
    allowed = SellerCategory.objects.filter(seller=seller).exclude(
        status__in=[SellerCategory.REJECTED, SellerCategory.SUSPENDED]).values('category_id')
    return visible_categories().filter(pk__in=allowed)


def seller_products(seller):
    return Product.objects.filter(seller=seller).select_related('category').order_by('-updated_at', '-pk')


def latest_reason(target, *, statuses, key):
    """The note the master gave the last time `target` moved to one of `statuses` (key is the field in `after`)."""
    meta = target._meta
    row = (AuditLog.objects.filter(target_app_label=meta.app_label, target_model=meta.model_name,
                                   target_id=str(target.pk), **{f'after__{key}__in': list(statuses)})
           .exclude(note='').order_by('-created_at', '-pk').first())
    return row.note if row else ''
