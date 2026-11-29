"""Shared factories for catalogue and seller-document tests."""
import datetime

from accounts.models import SellerProfile
from accounts.tests.helpers import make_seller as _make_seller
from catalogue.constants import PRODUCT_DRAFT
from catalogue.models import Category, DocumentType, Product, ProductImage, ProductVariant
from seller.models import SellerCategory, SellerDocument

TODAY = datetime.date.today()


def make_document_type(code='PAN', **overrides):
    defaults = {'label': code.title().replace('_', ' ')}
    defaults.update(overrides)
    return DocumentType.objects.create(code=code, **defaults)


def make_category(name='Food', parent=None, **overrides):
    return Category.objects.create(name=name, slug=name.lower().replace(' ', '-'), parent=parent, **overrides)


def make_approved_seller(email='approved-seller@example.com', **profile_fields):
    return _make_seller(email, status=SellerProfile.APPROVAL_APPROVED, **profile_fields)


def make_seller_category(seller, category, status=SellerCategory.APPROVED):
    return SellerCategory.objects.create(seller=seller, category=category, status=status)


def make_seller_document(seller, document_type, *, seller_category=None, status=SellerDocument.APPROVED,
                         expires_on=None, is_current=True):
    """Creates a document row without writing a file. The file name is a placeholder."""
    return SellerDocument.objects.create(
        seller=seller,
        document_type=document_type,
        seller_category=seller_category,
        file=f'sellers/{seller.pk}/{document_type.code}/placeholder.pdf',
        original_filename='placeholder.pdf',
        content_type='application/pdf',
        size_bytes=1024,
        file_sha256='0' * 64,
        status=status,
        expires_on=expires_on,
        is_current=is_current,
    )


def make_product(seller, category, *, status=PRODUCT_DRAFT, claims=None, title='Test Pickle',
                 with_variant=True, with_image=True):
    product = Product.objects.create(
        seller=seller,
        category=category,
        title=title,
        slug=title.lower().replace(' ', '-'),
        origin_village='Village',
        origin_district='District',
        origin_state='State',
        origin_pincode='110001',
        claims=claims or [],
        status=status,
    )
    if with_variant:
        make_variant(product)
    if with_image:
        make_image(product, is_primary=True)
    return product


_sku_counter = {'n': 0}


def make_variant(product, price_paise=49900, **overrides):
    _sku_counter['n'] += 1
    defaults = {
        'sku': f'SKU-{_sku_counter["n"]}',
        'label': '250g',
        'price_paise': price_paise,
        'gst_rate': 5,
        'hsn_code': '2001',
        'weight_grams': 300,
        'length_mm': 100,
        'width_mm': 80,
        'height_mm': 60,
    }
    defaults.update(overrides)
    return ProductVariant.objects.create(product=product, **defaults)


def make_image(product, is_primary=False, sort_order=0):
    return ProductImage.objects.create(
        product=product,
        file=f'products/test/{product.pk}-{sort_order}.png',
        alt_text='Front view',
        is_primary=is_primary,
        sort_order=sort_order,
    )
