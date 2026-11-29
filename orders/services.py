"""Order services. Stage 1 and 2 prerequisites: create an order and reserve stock. No Razorpay calls here."""
import datetime

from django.apps import apps
from django.core.exceptions import ValidationError
from django.db import transaction
from django.utils import timezone

from accounts.models import SellerProfile
from accounts.validators import validate_e164_phone
from audit.services import log_action
from catalogue import constants as c
from catalogue.models import ProductVariant

from . import stock
from .models import FeeConfig, FeeConfigMissing, Order, OrderItem, SellerOrder, generate_order_number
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


def _seller_discount_shares(rows, seller_discounts):
    """Spread each seller's discount over that seller's own lines only, in proportion to line totals."""
    shares = [0] * len(rows)
    sellers_in_cart = {row['seller_id'] for row in rows}
    for seller_id, amount in seller_discounts.items():
        if seller_id not in sellers_in_cart:
            raise ValidationError('A discount was given for a seller who is not in this order.')
        if amount < 0:
            raise ValidationError('Discounts cannot be negative.')
        indexes = [i for i, row in enumerate(rows) if row['seller_id'] == seller_id]
        parts = spread_proportionally(amount, [rows[i]['items'] for i in indexes])
        for index, part in zip(indexes, parts):
            shares[index] += part
    return shares


@transaction.atomic
def create_order(*, customer, client_token, lines, shipping_address, contact_phone, whatsapp_phone='',
                 seller_discounts=None, order_platform_discount_paise=0, shipping_paise=0,
                 now=None, request=None):
    """Create an order in PENDING_PAYMENT and reserve its stock. Idempotent per (customer, client_token).

    `lines`: dicts with `variant`, `quantity`, and optional `seller_discount_paise` and
    `platform_discount_paise` for that line.
    `seller_discounts`: {seller_id: paise}. Each seller's amount is spread over that seller's lines only.
    `order_platform_discount_paise`: platform-funded, spread across all lines.
    Lines are reserved in (variant id, ship-from id) order. Any refusal rolls back every reservation.
    """
    if not client_token or len(client_token) > 64:
        raise ValidationError('A checkout token is required.')
    existing = Order.objects.filter(customer=customer, client_token=client_token).first()
    if existing is not None:
        return existing

    now = now or timezone.now()
    if not lines:
        raise ValidationError('Your cart is empty.')
    try:
        validate_e164_phone(contact_phone)
        if whatsapp_phone:
            validate_e164_phone(whatsapp_phone)
    except ValidationError:
        raise ValidationError('Enter the contact phone number in international format, for example +919876543210.')
    try:
        config = FeeConfig.current(now)
    except FeeConfigMissing as error:
        raise ValidationError(str(error))

    rows = []
    for raw in lines:
        quantity = int(raw['quantity'])
        if quantity <= 0:
            raise ValidationError('Quantity must be at least 1.')
        variant = ProductVariant.objects.select_related('product__seller', 'product__category').get(pk=raw['variant'].pk)
        _assert_sellable(variant)
        ship_from = _default_ship_from(variant.product.seller)
        rows.append({
            'variant': variant,
            'quantity': quantity,
            'items': variant.price_paise * quantity,
            'seller_id': variant.product.seller_id,
            'ship_from': ship_from,
            'seller_discount': int(raw.get('seller_discount_paise', 0)),
            'platform_discount': int(raw.get('platform_discount_paise', 0)),
        })

    rows.sort(key=lambda row: (row['variant'].pk, row['ship_from'].pk))
    for row in rows:
        stock.reserve(row['variant'], row['ship_from'], row['quantity'])

    seller_shares = _seller_discount_shares(rows, seller_discounts or {})
    platform_shares = spread_proportionally(order_platform_discount_paise, [row['items'] for row in rows])
    for index, row in enumerate(rows):
        row['seller_discount'] += seller_shares[index]
        row['platform_discount'] += platform_shares[index]

    try:
        split = compute_split(
            [
                Line(
                    seller_id=row['seller_id'],
                    unit_price_paise=row['variant'].price_paise,
                    quantity=row['quantity'],
                    seller_discount_paise=row['seller_discount'],
                    platform_discount_paise=row['platform_discount'],
                )
                for row in rows
            ],
            fee_mode=config.fee_mode,
            commission_bps=config.commission_bps,
            shipping_paise=shipping_paise,
        )
    except PricingError as error:
        raise ValidationError(str(error))

    order = Order.objects.create(
        number=generate_order_number(now),
        customer=customer,
        client_token=client_token,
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

    seller_orders = {}
    ship_from_by_seller = {}
    for row in rows:
        ship_from_by_seller[row['seller_id']] = row['ship_from']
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

    for row, line in zip(rows, split.lines):
        variant = row['variant']
        OrderItem.objects.create(
            seller_order=seller_orders[row['seller_id']],
            variant=variant,
            product_title=variant.product.title,
            variant_label=variant.label,
            sku=variant.sku,
            hsn_code=variant.hsn_code,
            gst_rate=variant.gst_rate,
            unit_price_paise=variant.price_paise,
            quantity=row['quantity'],
            line_total_paise=line.items - line.seller_discount - line.platform_discount,
            seller_discount_paise=row['seller_discount'],
            platform_discount_paise=row['platform_discount'],
            commission_paise=line.commission,
            payable_paise=line.payable,
        )

    log_action(
        actor=customer,
        action='ORDER_CREATED',
        target=order,
        after={'total_paise': order.total_paise, 'sellers': len(seller_orders), 'status': order.status},
        request=request,
    )
    return order
