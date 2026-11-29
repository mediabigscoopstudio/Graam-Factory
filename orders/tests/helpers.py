"""Shared setup for money tests: a sellable product with stock, and a payout account."""
from accounts.tests.helpers import make_seller
from accounts.models import SellerProfile
from catalogue.constants import PRODUCT_LIVE
from catalogue.tests.helpers import make_category, make_product, make_seller_category, make_variant
from payments.models import SellerPayoutAccount
from seller.models import SellerCategory, ShipFromAddress, Stock

ADDRESS = {'name': 'Asha', 'line1': 'Ward 4', 'line2': '', 'city': 'Jhansi', 'state': 'Uttar Pradesh',
           'pincode': '284001', 'landmark': ''}


def make_sellable_seller(email, *, payout=True, approved=True, category_approved=True):
    profile = make_seller(email, status=SellerProfile.APPROVAL_APPROVED if approved else SellerProfile.APPROVAL_DRAFT)
    ShipFromAddress.objects.create(
        seller=profile, label='Warehouse', contact_name='Ops', phone='+919876543210', line1='Plot 1',
        city='Jhansi', state='Uttar Pradesh', pincode='284001', is_default=True,
    )
    if payout:
        SellerPayoutAccount.objects.create(
            seller=profile, razorpay_account_id=f'acc_{profile.pk}', activation_status=SellerPayoutAccount.ACTIVATED,
        )
    return profile


def make_sellable_variant(profile, category, *, price_paise=50000, stock=100, title='Mango Pickle',
                          category_status=SellerCategory.APPROVED, product_status=PRODUCT_LIVE):
    SellerCategory.objects.update_or_create(seller=profile, category=category, defaults={'status': category_status})
    product = make_product(profile, category, status=product_status, title=title, with_variant=False, with_image=False)
    variant = make_variant(product, price_paise=price_paise)
    address = profile.ship_from_addresses.get(is_default=True)
    Stock.objects.create(variant=variant, ship_from=address, quantity_on_hand=stock)
    return variant


__all__ = ['ADDRESS', 'make_sellable_seller', 'make_sellable_variant', 'make_category']
