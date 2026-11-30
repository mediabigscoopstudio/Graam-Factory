"""Stock reservation. Every change locks the Stock row first (select_for_update).

Reserved stock is held for an order until it is paid (then it is consumed), expires,
or is cancelled before dispatch (then it is returned).
"""
from django.core.exceptions import ValidationError

from seller.models import Stock


def _locked_stock(variant, ship_from):
    stock = Stock.objects.select_for_update().filter(variant=variant, ship_from=ship_from).first()
    if stock is None:
        raise ValidationError(f'{variant.sku} is not stocked at this location.')
    return stock


def reserve(variant, ship_from, quantity):
    stock = _locked_stock(variant, ship_from)
    available = stock.quantity_on_hand - stock.quantity_reserved
    if quantity > available:
        raise ValidationError(f'Only {max(available, 0)} of {variant.sku} left in stock.')
    stock.quantity_reserved += quantity
    stock.save(update_fields=['quantity_reserved', 'updated_at'])
    return stock


def release(variant, ship_from, quantity):
    stock = _locked_stock(variant, ship_from)
    if quantity > stock.quantity_reserved:
        raise ValidationError(f'Cannot release more than is reserved for {variant.sku}.')
    stock.quantity_reserved -= quantity
    stock.save(update_fields=['quantity_reserved', 'updated_at'])
    return stock


def consume(variant, ship_from, quantity):
    """Payment captured: reserved stock leaves the shelf."""
    stock = _locked_stock(variant, ship_from)
    if quantity > stock.quantity_reserved:
        raise ValidationError(f'Cannot consume more than is reserved for {variant.sku}.')
    stock.quantity_reserved -= quantity
    stock.quantity_on_hand -= quantity
    stock.save(update_fields=['quantity_reserved', 'quantity_on_hand', 'updated_at'])
    return stock


def restock(variant, ship_from, quantity):
    """A paid order was cancelled before dispatch: the units go back on the shelf."""
    stock = _locked_stock(variant, ship_from)
    stock.quantity_on_hand += quantity
    stock.save(update_fields=['quantity_on_hand', 'updated_at'])
    return stock


def _items_for(order):
    return [
        (item.variant, seller_order.ship_from, item.quantity)
        for seller_order in order.seller_orders.select_related('ship_from')
        for item in seller_order.items.select_related('variant')
    ]


def release_order_stock(order):
    """Return all reserved stock for an order (expiry or cancellation before dispatch)."""
    for variant, ship_from, quantity in _items_for(order):
        release(variant, ship_from, quantity)


def consume_order_stock(order):
    """Consume all reserved stock for an order (payment captured)."""
    for variant, ship_from, quantity in _items_for(order):
        consume(variant, ship_from, quantity)
