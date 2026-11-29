"""Order services. Stage 1: create an order and reserve stock. No Razorpay calls here."""
import datetime
from django.apps import apps
from django.core.exceptions import ValidationError
from django.db import transaction
from django.utils import timezone

from accounts.models import SellerProfile
from audit.services import log_action
from catalogue import constants as c
from catalogue.models import ProductVariant

from . import stock
from .models import FeeConfig, Order, OrderItem, SellerOrder, generate_order_number
from .pricing import Line, PricingError, compute_split, spread_proportionally

PAYMENT_WINDOW = datetime.timedelta(minutes=30)


def _seller_category_approved(seller, category):
    SellerCategory = apps.get_model('seller', 'SellerCategory')
    return SellerCategory.objects.filter(seller=seller, category=category, status=SellerCategory.APPROVED).exists()


def _payout_active(seller):
    SellerPayoutAccount = apps.get_model('payments', 'SellerPayoutAccount')
    return SellerPayoutAccount.objects.filter(
        seller=seller, activation_status=SellerPayoutAccount.ACTIVATED,
    ).exists()


def _default_ship_from(seller):
    ShipFromAddress = apps.get_model('seller', 'ShipFromAddress')
    address = ShipFromAddress.objects.filter(seller=seller, is_default=True, is_active=True).first()
    if address is None:
        raise ValidationError(f'{seller.business_name or "This seller"} has no default ship-from address.')
    return address


def _assert_sellable(variant):
    product = variant.product
    seller = product.seller
    if not variant.is_active:
        raise ValidationError(f'{variant.sku} is not available.')
    if product.status != c.PRODUCT_LIVE:
        raise ValidationError(f'{product.title} is not live.')
    if seller.approval_status != SellerProfile.APPROVAL_APPROVED:
        raise ValidationError(f'{product.title} is not sold right now (the seller is not approved).')
    if not _seller_category_approved(seller, product.category):
        raise ValidationError(f'{product.title} is not sold right now (the seller is not approved for this category).')
    if not _payout_active(seller):
        raise ValidationError(f'{product.title} cannot be bought yet (the seller has no active payout account).')


def _spread_order_level(total, weights):
    return spread_proportionally(total, weights) if total else [0 for _ in weights]


@transaction.atomic
def create_order(*, customer, lines, shipping_address, contact_phone, whatsapp_phone='',
                 order_seller_discount_paise=0, order_platform_discount_paise=0, now=None, request=None):
    """Create an order in PENDING_PAYMENT and reserve its stock.

    `lines`: list of dicts with `variant` (ProductVariant), `quantity`, and optional
    `seller_discount_paise` / `platform_discount_paise` for that line.
    Order-level discounts are spread across the lines in proportion to line totals.
    Everything happens in one transaction: a refused line undoes every reservation made so far.
    """
    now = now or timezone.now()
    if not lines:
        raise ValidationError('Your cart is empty.')

    config = FeeConfig.current(now)

    resolved = []
    for raw in lines:
        variant = raw['variant']
        quantity = int(raw['quantity'])
        if quantity <= 0:
            raise ValidationError('Quantity must be at least 1.')
        variant = ProductVariant.objects.select_related('product__seller', 'product__category').get(pk=variant.pk)
        _assert_sellable(variant)
        ship_from = _default_ship_from(variant.product.seller)
        stock.reserve(variant, ship_from, quantity)
        resolved.append({
            'variant': variant,
            'quantity': quantity,
            'ship_from': ship_from,
            'seller_discount': int(raw.get('seller_discount_paise', 0)),
            'platform_discount': int(raw.get('platform_discount_paise', 0)),
        })

    items = [r['variant'].price_paise * r['quantity'] for r in resolved]
    spread_s = _spread_order_level(order_seller_discount_paise, items)
    spread_p = _spread_order_level(order_platform_discount_paise, items)
    for index, row in enumerate(resolved):
        row['seller_discount'] += spread_s[index]
        row['platform_discount'] += spread_p[index]

    try:
        split = compute_split(
            [
                Line(
                    seller_id=row['variant'].product.seller_id,
                    unit_price_paise=row['variant'].price_paise,
                    quantity=row['quantity'],
                    seller_discount_paise=row['seller_discount'],
                    platform_discount_paise=row['platform_discount'],
                )
                for row in resolved
            ],
            fee_mode=config.fee_mode,
            commission_bps=config.commission_bps,
        )
    except PricingError as error:
        raise ValidationError(str(error))

    order = Order.objects.create(
        number=generate_order_number(now),
        customer=customer,
        contact_phone=contact_phone,
        whatsapp_phone=whatsapp_phone or '',
        shipping_address=shipping_address,
        status=Order.PENDING_PAYMENT,
        subtotal_paise=split.subtotal,
        seller_discount_paise=split.seller_discount,
        platform_discount_paise=split.platform_discount,
        buyer_fee_paise=split.buyer_fee,
        shipping_paise=split.shipping,
        total_paise=split.total,
        fee_mode=config.fee_mode,
        commission_bps=config.commission_bps,
        expires_at=now + PAYMENT_WINDOW,
    )

    ship_from_by_seller = {row['variant'].product.seller_id: row['ship_from'] for row in resolved}
    seller_orders = {}
    for seller_split in split.sellers:
        seller_orders[seller_split.seller_id] = SellerOrder.objects.create(
            order=order,
            seller_id=seller_split.seller_id,
            status=SellerOrder.PLACED,
            items_paise=seller_split.items,
            seller_discount_paise=seller_split.seller_discount,
            platform_discount_paise=seller_split.platform_discount,
            base_paise=seller_split.base,
            commission_paise=seller_split.commission,
            seller_payable_paise=seller_split.seller_payable,
            ship_from=ship_from_by_seller[seller_split.seller_id],
        )

    for row in resolved:
        variant = row['variant']
        seller_order = seller_orders[variant.product.seller_id]
        unit = variant.price_paise
        line_total = unit * row['quantity'] - row['seller_discount'] - row['platform_discount']
        OrderItem.objects.create(
            seller_order=seller_order,
            variant=variant,
            product_title=variant.product.title,
            variant_label=variant.label,
            sku=variant.sku,
            hsn_code=variant.hsn_code,
            gst_rate=variant.gst_rate,
            unit_price_paise=unit,
            quantity=row['quantity'],
            line_total_paise=line_total,
            seller_discount_paise=row['seller_discount'],
            platform_discount_paise=row['platform_discount'],
        )

    log_action(
        actor=customer,
        action='ORDER_CREATED',
        target=order,
        after={'total_paise': order.total_paise, 'sellers': len(seller_orders), 'status': order.status},
        request=request,
    )
    return order
