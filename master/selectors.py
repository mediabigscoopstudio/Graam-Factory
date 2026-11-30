"""Read-only querysets for the master dashboard. Views call these; nothing here writes."""
import datetime

from django.db.models import Case, CharField, Count, IntegerField, Min, OuterRef, Q, Subquery, Value, When
from django.db.models.functions import Cast, Coalesce
from django.utils import timezone

from accounts.models import SellerProfile
from accounts.seller_states import APPROVAL_STATUS_CHOICES, DOCS_SUBMITTED, SUSPENDED, UNDER_REVIEW
from audit.models import AuditLog
from catalogue import constants as catalogue_constants
from catalogue.constants import PRODUCT_SUBMITTED
from catalogue.models import Category, Product
from seller.models import SellerDocument

WAITING_SELLER_STATUSES = (DOCS_SUBMITTED, UNDER_REVIEW)
EXPIRY_WINDOW_DAYS = 30
ATTENTION_LIMIT = 10
RECENT_ACTIVITY_LIMIT = 15


def sellers_by_status():
    counts = dict(
        SellerProfile.objects.values_list('approval_status')
        .annotate(total=Count('id'))
        .values_list('approval_status', 'total')
    )
    return [(code, label, counts.get(code, 0)) for code, label in APPROVAL_STATUS_CHOICES]


def waiting_sellers():
    return SellerProfile.objects.filter(approval_status__in=WAITING_SELLER_STATUSES)


def waiting_products():
    return Product.objects.filter(status=PRODUCT_SUBMITTED)


def overview_context():
    today = timezone.localdate()
    waiting = waiting_sellers().aggregate(count=Count('id'), oldest=Min('updated_at'))
    products = waiting_products().aggregate(count=Count('id'), oldest=Min('updated_at'))
    expiring = SellerDocument.objects.filter(
        is_current=True,
        status=SellerDocument.APPROVED,
        expires_on__gte=today,
        expires_on__lte=today + datetime.timedelta(days=EXPIRY_WINDOW_DAYS),
    ).count()
    return {
        'sellers_by_status': sellers_by_status(),
        'waiting_sellers_count': waiting['count'],
        'waiting_sellers_oldest': waiting['oldest'],
        'waiting_products_count': products['count'],
        'waiting_products_oldest': products['oldest'],
        'expiring_documents_count': expiring,
        'suspended_sellers_count': SellerProfile.objects.filter(approval_status=SUSPENDED).count(),
        'attention_sellers': waiting_sellers().select_related('user').order_by('updated_at')[:ATTENTION_LIMIT],
        'attention_products': waiting_products().select_related('seller__user', 'category').order_by(
            'updated_at'
        )[:ATTENTION_LIMIT],
        'recent_activity': AuditLog.objects.select_related('actor').order_by('-created_at')[
            :RECENT_ACTIVITY_LIMIT
        ],
    }


def seller_list(filters):
    queryset = SellerProfile.objects.select_related('user')
    q = (filters.get('q') or '').strip()
    if q:
        queryset = queryset.filter(
            Q(business_name__icontains=q)
            | Q(legal_name__icontains=q)
            | Q(phone__icontains=q)
            | Q(user__email__icontains=q)
        )
    if filters.get('queue') == 'waiting':
        queryset = queryset.filter(approval_status__in=WAITING_SELLER_STATUSES)
    if filters.get('status'):
        queryset = queryset.filter(approval_status=filters['status'])
    if filters.get('category'):
        queryset = queryset.filter(seller_categories__category=filters['category']).distinct()
    # Oldest waiting first: the sellers that have been in the queue longest come first.
    return queryset.order_by('updated_at', 'pk')


def product_list(filters):
    queryset = Product.objects.select_related('seller__user', 'category')
    if filters.get('status'):
        queryset = queryset.filter(status=filters['status'])
    if filters.get('category'):
        queryset = queryset.filter(category=filters['category'])
    q = (filters.get('q') or '').strip()
    if q:
        queryset = queryset.filter(
            Q(title__icontains=q) | Q(seller__business_name__icontains=q) | Q(seller__user__email__icontains=q)
        )
    # Submitted products first, oldest first; then everything else by age.
    return queryset.annotate(
        submitted_first=Case(
            When(status=PRODUCT_SUBMITTED, then=Value(0)),
            default=Value(1),
            output_field=IntegerField(),
        )
    ).order_by('submitted_first', 'updated_at', 'pk')


def audit_list(filters):
    queryset = AuditLog.objects.select_related('actor')
    if filters.get('actor'):
        queryset = queryset.filter(actor__email__icontains=filters['actor'])
    if filters.get('action'):
        queryset = queryset.filter(action__icontains=filters['action'])
    if filters.get('target'):
        queryset = queryset.filter(target_model__icontains=filters['target'])
    if filters.get('date_from'):
        queryset = queryset.filter(created_at__date__gte=filters['date_from'])
    if filters.get('date_to'):
        queryset = queryset.filter(created_at__date__lte=filters['date_to'])
    return queryset.order_by('-created_at', '-pk')


def qualify_queue(filters):
    """Submitted products, oldest submission first. The submission time is the audit row that moved it to
    SUBMITTED (a category change during review does not send it to the back)."""
    submitted_at = (AuditLog.objects
                    .filter(target_app_label='catalogue', target_model='product',
                            target_id=Cast(OuterRef('pk'), CharField()),
                            action='PRODUCT_STATUS_CHANGED', after__status=PRODUCT_SUBMITTED)
                    .order_by('-created_at').values('created_at')[:1])
    queryset = (Product.objects.filter(status=PRODUCT_SUBMITTED)
                .select_related('seller__user', 'category')
                .annotate(submitted_at=Coalesce(Subquery(submitted_at), 'updated_at')))
    if filters.get('category'):
        queryset = queryset.filter(category=filters['category'])
    q = (filters.get('q') or '').strip()
    if q:
        queryset = queryset.filter(Q(seller__business_name__icontains=q) | Q(seller__user__email__icontains=q)
                                   | Q(title__icontains=q))
    return queryset.order_by('submitted_at', 'pk')


def qualify_count():
    return Product.objects.filter(status=PRODUCT_SUBMITTED).count()


def category_tree():
    """Every category in tree order (parents, then their children) with product counts and button states."""
    own_total = dict(Product.objects.values_list('category_id').annotate(n=Count('pk')))
    own_live = dict(Product.objects.filter(status=catalogue_constants.PRODUCT_LIVE)
                    .values_list('category_id').annotate(n=Count('pk')))
    categories = list(Category.objects.select_related('parent').order_by('sort_order', 'name', 'pk'))
    children = {}
    for category in categories:
        children.setdefault(category.parent_id, []).append(category)
    rows = []

    def walk(parent_id, depth):
        siblings = children.get(parent_id, [])
        for index, category in enumerate(siblings):
            kids = children.get(category.pk, [])
            family = [category.pk, *[k.pk for k in kids]]
            rows.append({
                'category': category, 'depth': depth, 'is_first': index == 0, 'is_last': index == len(siblings) - 1,
                'products': sum(own_total.get(pk, 0) for pk in family),
                'live': sum(own_live.get(pk, 0) for pk in family),
                'own_products': own_total.get(category.pk, 0),
                'has_children': bool(kids),
            })
            walk(category.pk, depth + 1)

    walk(None, 0)
    return rows
