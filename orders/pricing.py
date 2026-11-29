"""The money split. Pure functions, integer paise only, no database and no Django imports.

Rules (plan section 5):
- base        = items - seller-funded discounts
- commission  = 5% of base (commission_bps), rounded half up, once per seller per order
- payable     = base - commission (SELLER_COMMISSION) or base (BUYER_FEE)
- platform-funded discounts reduce what the customer pays but not base; the platform absorbs them.
- The platform keeps total - sum(payable). It must not be negative.
"""
from dataclasses import dataclass, field

SELLER_COMMISSION = 'SELLER_COMMISSION'
BUYER_FEE = 'BUYER_FEE'
FEE_MODES = (SELLER_COMMISSION, BUYER_FEE)
MAX_COMMISSION_BPS = 3000


class PricingError(ValueError):
    """Raised for any input the split cannot honour. The message is safe to show."""


@dataclass(frozen=True)
class Line:
    seller_id: int
    unit_price_paise: int
    quantity: int
    seller_discount_paise: int = 0
    platform_discount_paise: int = 0

    @property
    def items(self):
        return self.unit_price_paise * self.quantity


@dataclass
class SellerSplit:
    seller_id: int
    items: int = 0
    seller_discount: int = 0
    platform_discount: int = 0
    base: int = 0
    commission: int = 0
    seller_payable: int = 0
    buyer_fee: int = 0


@dataclass
class Split:
    fee_mode: str
    commission_bps: int
    sellers: list = field(default_factory=list)
    subtotal: int = 0
    seller_discount: int = 0
    platform_discount: int = 0
    buyer_fee: int = 0
    shipping: int = 0
    total: int = 0

    @property
    def seller_payable_total(self):
        return sum(s.seller_payable for s in self.sellers)

    @property
    def platform_retained(self):
        """What the platform keeps: the customer's total less every seller's payable."""
        return self.total - self.seller_payable_total


def round_half_up(numerator, denominator):
    """Integer division rounding half up. Both arguments are non-negative."""
    return (numerator + denominator // 2) // denominator


def commission_for(base_paise, commission_bps):
    return round_half_up(base_paise * commission_bps, 10000)


def spread_proportionally(amount, weights):
    """Split `amount` across `weights` so the parts add up exactly (largest remainder method).

    Ties go to the earlier position so the result is deterministic.
    """
    if amount < 0:
        raise PricingError('Cannot spread a negative amount.')
    if any(w < 0 for w in weights):
        raise PricingError('Weights cannot be negative.')
    total_weight = sum(weights)
    if total_weight == 0:
        if amount == 0:
            return [0 for _ in weights]
        raise PricingError('Cannot spread an amount across zero weight.')
    shares = [amount * w // total_weight for w in weights]
    remainders = [(amount * w) % total_weight for w in weights]
    leftover = amount - sum(shares)
    order = sorted(range(len(weights)), key=lambda i: (-remainders[i], i))
    for i in order[:leftover]:
        shares[i] += 1
    return shares


def _validate_line(line):
    if line.quantity <= 0:
        raise PricingError('Quantity must be at least 1.')
    if line.unit_price_paise <= 0:
        raise PricingError('Unit price must be positive.')
    if line.seller_discount_paise < 0 or line.platform_discount_paise < 0:
        raise PricingError('Discounts cannot be negative.')
    if line.seller_discount_paise + line.platform_discount_paise > line.items:
        raise PricingError('Discounts cannot be larger than the line total.')


def compute_split(lines, fee_mode=SELLER_COMMISSION, commission_bps=500, shipping_paise=0):
    if not lines:
        raise PricingError('The order has no lines.')
    if fee_mode not in FEE_MODES:
        raise PricingError(f'Unknown fee mode: {fee_mode}.')
    if not (0 <= commission_bps <= MAX_COMMISSION_BPS):
        raise PricingError('Commission must be between 0 and 30%.')
    if shipping_paise < 0:
        raise PricingError('Shipping cannot be negative.')

    per_seller = {}
    for line in lines:
        _validate_line(line)
        split = per_seller.setdefault(line.seller_id, SellerSplit(seller_id=line.seller_id))
        split.items += line.items
        split.seller_discount += line.seller_discount_paise
        split.platform_discount += line.platform_discount_paise

    result = Split(fee_mode=fee_mode, commission_bps=commission_bps, shipping=shipping_paise)
    for split in per_seller.values():
        split.base = split.items - split.seller_discount
        split.commission = commission_for(split.base, commission_bps)
        if fee_mode == SELLER_COMMISSION:
            split.seller_payable = split.base - split.commission
            split.buyer_fee = 0
        else:
            split.seller_payable = split.base
            split.buyer_fee = split.commission
        result.sellers.append(split)
        result.subtotal += split.items
        result.seller_discount += split.seller_discount
        result.platform_discount += split.platform_discount
        result.buyer_fee += split.buyer_fee

    result.total = (result.subtotal - result.seller_discount - result.platform_discount
                    + result.buyer_fee + result.shipping)
    if result.platform_retained < 0:
        raise PricingError('Platform-funded discounts are larger than the platform commission on this order.')
    return result
